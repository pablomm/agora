"""
Electoral lists ingestion (`electoral_candidacies`):
1. Pure-Python parser for Ministry of Interior `infoelectoral` fixed-width `.DAT` files
   (`03` candidaturas and `04` candidatos, directly or inside `.zip` archives).
2. CSV / JSON electoral list parser.
3. BOE candidacy proclamation XML parser (`xml.php?id=BOE-A-...`).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

from common.db_loader import InvestigationLoader
from common.normalize import normalize_name
from common.paths import raw_dir

from ..borme_boe._http import HttpStatusError, bytes_sha256, fetch_and_cache, file_sha256
from ..borme_boe.boe_events import BOE_SUMARIO_URL, BOE_XML_URL, _as_list, _iter_dates

log = logging.getLogger(__name__)

PIPELINE = "electoral_officials"

_ELECTION_TYPE_CODES: dict[str, str] = {
    "01": "referendum",
    "02": "congreso",
    "03": "senado",
    "04": "municipales",
    "05": "autonomicas",
    "06": "cabildos",
    "07": "europeas",
}


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def parse_infoelectoral_03(raw: bytes | str) -> dict[str, dict[str, str]]:
    """
    Parse fixed-width `infoelectoral` `03*` (Candidaturas) records.
    Returns map `party_code -> {siglas, name, election_type, year, month}`.
    """
    text = _decode_text(raw) if isinstance(raw, bytes) else raw
    parties: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        if len(line) < 25:
            continue
        etype_code = line[0:2].strip()
        year = line[2:6].strip()
        month = line[6:8].strip()
        party_code = line[9:15].strip()
        siglas = line[15:65].strip()
        denom = line[65:215].strip()
        if not party_code:
            continue
        parties[party_code] = {
            "party_code": party_code,
            "siglas": siglas,
            "party_name": denom or siglas or f"Candidatura {party_code}",
            "election_type": _ELECTION_TYPE_CODES.get(etype_code, "municipales"),
            "year": year,
            "month": month,
        }
    return parties


def parse_infoelectoral_04(
    raw: bytes | str,
    parties_by_code: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """
    Parse fixed-width `infoelectoral` `04*` (Candidatos) records.
    Layout (0-indexed):
      0:2   tipo_eleccion
      2:6   año
      6:8   mes
      8:9   vuelta
      9:11  cod_provincia (99 = nacional/autonómica única)
      11:12 distrito
      12:15 cod_municipio (999 = provincial)
      15:21 cod_candidatura
      21:24 orden (3 digits)
      24:25 tipo (T=Titular, S=Suplente)
      25:50 nombre (25 chars)
      50:75 apellido1 (25 chars)
      75:100 apellido2 (25 chars)
      100:101 sexo
      101:109 fecha_nacimiento
      109:119 dni
      119:120 elegido (S/N)
    """
    text = _decode_text(raw) if isinstance(raw, bytes) else raw
    parties = parties_by_code or {}
    records: list[dict[str, Any]] = []

    for line in text.splitlines():
        if len(line) < 75:
            continue
        etype_code = line[0:2].strip()
        year_s = line[2:6].strip()
        month_s = line[6:8].strip()
        if not year_s.isdigit():
            continue
        year = int(year_s)
        month = month_s.zfill(2) if month_s.isdigit() else "01"
        election_date = f"{year:04d}-{month}-01"

        prov = line[9:11].strip().zfill(2) if line[9:11].strip().isdigit() else None
        mun3 = line[12:15].strip()
        party_code = line[15:21].strip()
        orden_raw = line[21:24].strip()
        tipo_cand = line[24:25].strip().upper()
        nombre = line[25:50].strip()
        ap1 = line[50:75].strip()
        ap2 = line[75:100].strip() if len(line) > 75 else ""
        elegido_raw = line[119:120].strip().upper() if len(line) >= 120 else ""

        full_name = " ".join(p for p in (nombre, ap1, ap2) if p).strip()
        if not full_name:
            continue

        province_code = prov if prov and prov != "99" else None
        municipality_code = (
            f"{province_code}{mun3.zfill(3)}"
            if province_code and mun3.isdigit() and mun3 != "999"
            else None
        )

        party_info = parties.get(party_code) or {}
        party_name = party_info.get("party_name") or party_info.get("siglas") or f"Candidatura {party_code}"
        election_type = _ELECTION_TYPE_CODES.get(etype_code, party_info.get("election_type", "municipales"))

        pos_order = int(orden_raw) if orden_raw.isdigit() else None
        elected: int | None = None
        if elegido_raw in ("S", "1", "Y"):
            elected = 1
        elif elegido_raw in ("N", "0"):
            elected = 0

        records.append(
            {
                "election_type": election_type,
                "election_date": election_date,
                "year": year,
                "province_code": province_code,
                "municipality_code": municipality_code,
                "constituency_name": None,
                "party_code": party_code or None,
                "party_name": party_name,
                "candidate_name_raw": full_name,
                "position_order": pos_order,
                "is_substitute": 1 if tipo_cand == "S" else 0,
                "elected": elected,
            }
        )
    return records


def parse_infoelectoral_dat_pair(
    dat04_source: Path | bytes | str,
    dat03_source: Path | bytes | str | None = None,
) -> list[dict[str, Any]]:
    """Parse `03` (optional) + `04` `infoelectoral` fixed-width `.DAT` files."""
    parties: dict[str, dict[str, str]] = {}
    if dat03_source is not None:
        raw03 = dat03_source.read_bytes() if isinstance(dat03_source, Path) else dat03_source
        parties = parse_infoelectoral_03(raw03)
    raw04 = dat04_source.read_bytes() if isinstance(dat04_source, Path) else dat04_source
    return parse_infoelectoral_04(raw04, parties)


def parse_electoral_csv_json(path: Path) -> list[dict[str, Any]]:
    """Parse normalized CSV or JSON electoral candidate lists."""
    raw = path.read_bytes()
    if path.suffix.lower() == ".json":
        data = json.loads(raw)
        rows = data if isinstance(data, list) else data.get("records") or data.get("candidates") or []
    else:
        text = _decode_text(raw)
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)

    records: list[dict[str, Any]] = []
    for row in rows:
        name = (
            row.get("candidate_name_raw")
            or row.get("candidate_name")
            or row.get("full_name")
            or row.get("nombre_completo")
            or " ".join(
                str(row.get(k) or "").strip()
                for k in ("nombre", "apellido1", "apellido2", "apellidos")
                if row.get(k)
            )
        )
        name = str(name or "").strip()
        if not name:
            continue
        party = str(
            row.get("party_name")
            or row.get("partido")
            or row.get("candidatura")
            or row.get("siglas")
            or "Independiente"
        ).strip()
        edate = str(row.get("election_date") or row.get("fecha") or "2023-05-28").strip()[:10]
        yr_raw = row.get("year") or row.get("anio") or edate[:4]
        year = int(yr_raw) if str(yr_raw).isdigit() else 2023
        etype = str(row.get("election_type") or row.get("tipo_eleccion") or "municipales").strip().lower()

        prov = row.get("province_code") or row.get("provincia_code") or row.get("cpro")
        mun = row.get("municipality_code") or row.get("municipio_code") or row.get("ine")
        constituency = row.get("constituency_name") or row.get("circunscripcion") or row.get("provincia") or row.get("municipio")

        pos_raw = row.get("position_order") or row.get("orden")
        pos = int(pos_raw) if str(pos_raw or "").strip().isdigit() else None
        sub_raw = str(row.get("is_substitute") or row.get("suplente") or "0").strip().lower()
        el_raw = row.get("elected") if row.get("elected") is not None else row.get("elegido")
        elected: int | None = None
        if el_raw is not None and str(el_raw).strip() != "":
            elected = 1 if str(el_raw).strip().lower() in ("1", "true", "s", "si", "yes") else 0

        records.append(
            {
                "election_type": etype,
                "election_date": edate,
                "year": year,
                "province_code": str(prov).strip().zfill(2) if prov and str(prov).strip().isdigit() else None,
                "municipality_code": str(mun).strip().zfill(5) if mun and str(mun).strip().isdigit() else None,
                "constituency_name": str(constituency).strip() if constituency else None,
                "party_code": str(row.get("party_code")).strip() if row.get("party_code") else None,
                "party_name": party,
                "candidate_name_raw": name,
                "position_order": pos,
                "is_substitute": 1 if sub_raw in ("1", "true", "s", "si", "yes") else 0,
                "elected": elected,
            }
        )
    return records


_CIRC_RE = re.compile(
    r"Circunscripci[oó]n(?:\s+electoral)?\s+(?:de|del)\s+([A-ZÁÉÍÓÚÜÑa-záéíóúüñ/\- ]+)",
    re.IGNORECASE,
)
_CAND_PARTY_RE = re.compile(
    r"(?:Candidatura\s+n[uú]m\.?\s*\d*\s*[:.\-]\s*|PARTIDO\s*:\s*)(.+)",
    re.IGNORECASE,
)
_NUMBERED_CAND_RE = re.compile(
    r"^\s*(\d{1,3})\.\s*(?:Don|Doña|D\.|Dña\.)?\s*(.+?)(?:\s*\((?:Independiente|Suplente)\))?\.?\s*$",
    re.IGNORECASE,
)


def parse_boe_proclamation_xml(xml_bytes: bytes | str) -> dict[str, Any]:
    """
    Parse a BOE electoral candidacy proclamation XML (`BOE-A-...`) into
    metadata + list of candidate records.
    """
    text = xml_bytes.decode("utf-8", errors="replace") if isinstance(xml_bytes, bytes) else xml_bytes
    if text.lstrip()[:200].lower().startswith(("<!doctype html", "<html")):
        raise ValueError("BOE proclamation XML returned HTML")
    root = ET.fromstring(text)

    meta = root.find("metadatos")
    boe_id = (meta.findtext("identificador") if meta is not None else "") or ""
    titulo = (meta.findtext("titulo") if meta is not None else "") or ""
    fecha_pub = (meta.findtext("fecha_publicacion") if meta is not None else "") or ""
    pub_date = (
        f"{fecha_pub[:4]}-{fecha_pub[4:6]}-{fecha_pub[6:8]}"
        if re.fullmatch(r"\d{8}", fecha_pub.strip())
        else date.today().isoformat()
    )
    year = int(pub_date[:4])

    t_norm = normalize_name(titulo)
    election_type = "congreso"
    if "SENADO" in t_norm:
        election_type = "senado"
    elif "PARLAMENTO EUROPEO" in t_norm or "EUROPEA" in t_norm:
        election_type = "europeas"
    elif "MUNICIPAL" in t_norm or "LOCAL" in t_norm:
        election_type = "municipales"
    elif "AUTONOM" in t_norm or "PARLAMENTO DE" in t_norm or "ASAMBLEA" in t_norm or "CORTES" in t_norm:
        election_type = "autonomicas"

    current_constituency: str | None = None
    current_party: str | None = None
    is_substitute = 0
    candidates: list[dict[str, Any]] = []

    texto_el = root.find("texto")
    if texto_el is not None:
        for p in texto_el.findall(".//p"):
            ptxt = re.sub(r"\s+", " ", "".join(p.itertext()).replace("\xa0", " ")).strip()
            if not ptxt:
                continue
            cm = _CIRC_RE.search(ptxt)
            if cm:
                current_constituency = cm.group(1).strip().rstrip(".:")
                is_substitute = 0
                continue
            pm = _CAND_PARTY_RE.match(ptxt)
            if pm:
                current_party = pm.group(1).strip().rstrip(".")
                is_substitute = 0
                continue
            p_up = normalize_name(ptxt)
            if p_up in ("SUPLENTES", "SUPLENTES:", "CANDIDATOS SUPLENTES"):
                is_substitute = 1
                continue
            if p_up in ("TITULARES", "TITULARES:"):
                is_substitute = 0
                continue

            nm = _NUMBERED_CAND_RE.match(ptxt)
            if nm and current_party:
                pos = int(nm.group(1))
                cand_name = nm.group(2).strip().rstrip(".,;")
                if "(SUPLENTE" in cand_name.upper():
                    cand_name = re.sub(r"\(SUPLENTE.*?\)", "", cand_name, flags=re.IGNORECASE).strip()
                    sub_flag = 1
                else:
                    sub_flag = is_substitute
                if cand_name:
                    candidates.append(
                        {
                            "election_type": election_type,
                            "election_date": pub_date,
                            "year": year,
                            "province_code": None,
                            "municipality_code": None,
                            "constituency_name": current_constituency,
                            "party_code": None,
                            "party_name": current_party,
                            "candidate_name_raw": cand_name,
                            "position_order": pos,
                            "is_substitute": sub_flag,
                            "elected": None,
                        }
                    )

    return {
        "boe_id": boe_id.strip(),
        "titulo": titulo.strip(),
        "published_at": pub_date,
        "candidates": candidates,
    }


def _persist_candidates(
    loader: InvestigationLoader,
    candidates: list[dict[str, Any]],
    *,
    source_id: str,
    run_id: str,
    boe_event_id: str | None = None,
    source_url: str | None = None,
) -> tuple[int, int]:
    upserted = 0
    skipped = 0
    for cand in candidates:
        try:
            pid = loader.upsert_person(
                source_id=source_id,
                ingestion_run_id=run_id,
                full_name=cand["candidate_name_raw"],
                is_deanonymized=1,
                deanonymized_method="native",
            )
            terr_id = loader.resolve_territory_id(
                municipality_code=cand.get("municipality_code"),
                province_code=cand.get("province_code"),
                name=cand.get("constituency_name"),
            )
            loader.upsert_electoral_candidacy(
                election_type=cand["election_type"],
                election_date=cand["election_date"],
                year=cand["year"],
                party_name=cand["party_name"],
                person_id=pid,
                candidate_name_raw=cand["candidate_name_raw"],
                source_id=source_id,
                ingestion_run_id=run_id,
                territory_id=terr_id,
                constituency_name=cand.get("constituency_name"),
                party_code=cand.get("party_code"),
                position_order=cand.get("position_order"),
                is_substitute=cand.get("is_substitute", 0),
                elected=cand.get("elected"),
                boe_event_id=boe_event_id,
                source_url=source_url,
            )
            upserted += 1
        except Exception as exc:
            skipped += 1
            log.warning("Skipped electoral candidate %s: %s", cand.get("candidate_name_raw"), exc)
    return upserted, skipped


def ingest_electoral_local(
    local_path: Path | str,
    *,
    db_path: Path | str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """
    Ingest local electoral files:
    - Directory containing `03*.DAT` + `04*.DAT` (or CSV/JSON/XML)
    - `.zip` archive containing `03*.DAT` + `04*.DAT`
    - Single `04*.DAT`, `.csv`, `.json`, or BOE proclamation `.xml`
    """
    path = Path(local_path)
    if not path.exists():
        raise FileNotFoundError(f"Electoral input path not found: {path}")

    candidates: list[dict[str, Any]] = []
    source_id = "infoelectoral"
    boe_event_id: str | None = None
    ref_file = path

    if path.is_dir():
        dat04_files = sorted(path.glob("04*.DAT")) + sorted(path.glob("04*.dat"))
        dat03_files = sorted(path.glob("03*.DAT")) + sorted(path.glob("03*.dat"))
        if dat04_files:
            ref_file = dat04_files[0]
            dat03 = dat03_files[0] if dat03_files else None
            candidates = parse_infoelectoral_dat_pair(dat04_files[0], dat03)
        else:
            for f in sorted(path.iterdir()):
                if f.suffix.lower() in (".csv", ".json"):
                    ref_file = f
                    candidates.extend(parse_electoral_csv_json(f))
                elif f.suffix.lower() == ".xml":
                    ref_file = f
                    parsed = parse_boe_proclamation_xml(f.read_bytes())
                    candidates.extend(parsed["candidates"])
                    source_id = "boe_electoral"
    elif path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            n04 = [n for n in names if Path(n).name.startswith("04") and n.lower().endswith(".dat")]
            n03 = [n for n in names if Path(n).name.startswith("03") and n.lower().endswith(".dat")]
            if not n04:
                raise ValueError(f"No 04*.DAT candidate file found inside {path}")
            raw04 = zf.read(n04[0])
            raw03 = zf.read(n03[0]) if n03 else None
            candidates = parse_infoelectoral_dat_pair(raw04, raw03)
    elif path.suffix.lower() == ".dat":
        # Auto-look for sibling 03*.DAT
        sibling03 = None
        if path.name.startswith("04"):
            cand03 = path.with_name("03" + path.name[2:])
            if cand03.exists():
                sibling03 = cand03
        candidates = parse_infoelectoral_dat_pair(path, sibling03)
    elif path.suffix.lower() in (".csv", ".json"):
        candidates = parse_electoral_csv_json(path)
    elif path.suffix.lower() == ".xml":
        source_id = "boe_electoral"
        parsed = parse_boe_proclamation_xml(path.read_bytes())
        candidates = parsed["candidates"]
    else:
        raise ValueError(f"Unsupported electoral file format: {path}")

    subset = candidates[:limit] if limit is not None else candidates
    digest = file_sha256(ref_file) if ref_file.is_file() else bytes_sha256(str(ref_file).encode())

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id=source_id,
            pipeline_name=PIPELINE,
            raw_path=ref_file,
            raw_sha256=digest,
        )
        try:
            with loader.con:
                upserted, skipped = _persist_candidates(
                    loader,
                    subset,
                    source_id=source_id,
                    run_id=run_id,
                    boe_event_id=boe_event_id,
                    source_url=str(ref_file),
                )
            loader.finish_run(
                run_id,
                records_read=len(subset),
                records_upserted=upserted,
                records_skipped=skipped,
                coverage_status="full_direct",
            )
        except Exception as exc:
            loader.fail_run(
                run_id,
                str(exc),
                records_read=len(subset),
                coverage_status="unavailable_with_reason",
            )
            raise

    return {
        "source_id": source_id,
        "run_id": run_id,
        "read": len(subset),
        "upserted": upserted,
        "skipped": skipped,
    }


def ingest_electoral_boe(
    db_path: Path | str | None = None,
    *,
    days: int = 7,
    limit: int = 100,
    refresh: bool = False,
) -> dict[str, Any]:
    """Scan recent BOE summaries for electoral candidacy proclamations and ingest them."""
    today_dir = raw_dir(PIPELINE, date.today().isoformat())
    dates = _iter_dates(days, None, None)

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id="boe_electoral",
            pipeline_name=PIPELINE,
            raw_path=today_dir,
            meta={"days": days, "limit": limit},
        )
        read_count = 0
        upserted = 0
        skipped = 0
        proclamation_ids: list[str] = []
        payload_hasher = hashlib.sha256()
        hashed_any = False

        try:
            for d in dates:
                ymd = d.strftime("%Y%m%d")
                sum_url = BOE_SUMARIO_URL.format(ymd=ymd)
                sum_path = today_dir / f"boe_sumario_{ymd}.json"
                try:
                    raw_bytes = fetch_and_cache(sum_url, sum_path, accept="application/json", refresh=refresh)
                except HttpStatusError as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                payload_hasher.update(raw_bytes)
                hashed_any = True
                data = json.loads(raw_bytes)
                sumario = (data.get("data") or {}).get("sumario") or {}
                for diario in _as_list(sumario.get("diario")):
                    for sec in _as_list(diario.get("seccion")):
                        for dept in _as_list(sec.get("departamento")):
                            items = list(_as_list(dept.get("item")))
                            for epig in _as_list(dept.get("epigrafe")):
                                items.extend(_as_list(epig.get("item")))
                            for item in items:
                                if not isinstance(item, dict):
                                    continue
                                title = str(item.get("titulo") or "")
                                t_norm = normalize_name(title)
                                if "CANDIDATURA" in t_norm and ("PROCLAM" in t_norm or "JUNTA ELECTORAL" in t_norm or "ELECCIONES" in t_norm):
                                    bid = str(item.get("identificador") or "").strip()
                                    if bid:
                                        proclamation_ids.append(bid)

            with loader.con:
                for bid in proclamation_ids:
                    if limit and read_count >= limit:
                        break
                    xml_url = BOE_XML_URL.format(boe_id=bid)
                    xml_bytes = fetch_and_cache(xml_url, today_dir / f"{bid}.xml", accept="application/xml,text/xml", refresh=refresh)
                    payload_hasher.update(xml_bytes)
                    hashed_any = True
                    parsed = parse_boe_proclamation_xml(xml_bytes)
                    ev_id = loader.upsert_boe_event(
                        event_id=f"boe:{bid}",
                        gazette="BOE",
                        section="3",
                        published_at=parsed["published_at"],
                        boe_id=bid,
                        title=parsed["titulo"] or f"Proclamación candidaturas {bid}",
                        department_name="Junta Electoral",
                        event_type="electoral",
                        source_url=xml_url,
                        source_id="boe_electoral",
                        ingestion_run_id=run_id,
                    )
                    cands = parsed["candidates"]
                    if limit:
                        cands = cands[: max(limit - read_count, 0)]
                    read_count += len(cands)
                    u, s = _persist_candidates(
                        loader,
                        cands,
                        source_id="boe_electoral",
                        run_id=run_id,
                        boe_event_id=ev_id,
                        source_url=xml_url,
                    )
                    upserted += u
                    skipped += s

            if not hashed_any:
                payload_hasher.update(
                    json.dumps(
                        {"dates": [d.isoformat() for d in dates], "proclamation_docs": proclamation_ids},
                        sort_keys=True,
                        ensure_ascii=False,
                    ).encode("utf-8")
                )

            loader.finish_run(
                run_id,
                records_read=read_count,
                records_upserted=upserted,
                records_skipped=skipped,
                raw_sha256=payload_hasher.hexdigest(),
                meta={"proclamation_docs": proclamation_ids},
                coverage_status="full_direct" if proclamation_ids else "partial_direct",
            )
        except Exception as exc:
            loader.fail_run(
                run_id,
                str(exc),
                records_read=read_count,
                records_upserted=upserted,
                records_skipped=skipped,
                coverage_status="unavailable_with_reason",
            )
            raise

    return {
        "source_id": "boe_electoral",
        "run_id": run_id,
        "proclamation_docs": len(proclamation_ids),
        "read": read_count,
        "upserted": upserted,
        "skipped": skipped,
    }
