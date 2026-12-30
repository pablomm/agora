"""
BDNS / SNPSAP (Base de Datos Nacional de Subvenciones) REST API client & loader.

Covers `ESTATAL` (`tipoAdministracion=C`), `AUTONOMICA` (`tipoAdministracion=A`, all 17 CCAA +
Ceuta/Melilla via `nivel2` & `/regiones`), and `LOCAL` (`tipoAdministracion=L`) concessions and
convocatorias from `https://www.infosubvenciones.es/bdnstrans/api/`.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

from common.db_loader import InvestigationLoader
from common.normalize import is_masked_nif, normalize_name, normalize_nif, sha1_12

from pipelines.procurement._http import bytes_sha256, fetch_json, get_raw_dir as raw_dir

log = logging.getLogger(__name__)

PIPELINE = "subsidies"
BDNS_BASE_URL = "https://www.infosubvenciones.es/bdnstrans/api"

CCAA_TO_NUTS2: dict[str, str] = {
    "01": "ES61", "02": "ES24", "03": "ES12", "04": "ES53", "05": "ES70",
    "06": "ES13", "07": "ES41", "08": "ES42", "09": "ES51", "10": "ES52",
    "11": "ES43", "12": "ES11", "13": "ES30", "14": "ES62", "15": "ES22",
    "16": "ES21", "17": "ES23", "18": "ES63", "19": "ES64",
}

_CCAA_NIVEL2_MAP: list[tuple[str, str]] = [
    ("ANDALUCIA", "01"),
    ("ARAGON", "02"),
    ("ASTURIAS", "03"),
    ("BALEARS", "04"),
    ("BALEARES", "04"),
    ("CANARIAS", "05"),
    ("CANTABRIA", "06"),
    ("CASTILLA Y LEON", "07"),
    ("CASTILLA LA MANCHA", "08"),
    ("CATALUNA", "09"),
    ("CATALUNYA", "09"),
    ("VALENCIANA", "10"),
    ("VALENCIA", "10"),
    ("EXTREMADURA", "11"),
    ("GALICIA", "12"),
    ("MADRID", "13"),
    ("MURCIA", "14"),
    ("NAVARRA", "15"),
    ("PAIS VASCO", "16"),
    ("EUSKADI", "16"),
    ("RIOJA", "17"),
    ("CEUTA", "18"),
    ("MELILLA", "19"),
]

_PERSON_NIF_RE = re.compile(r"^(?:\d{8}[A-Z]|[XYZ]\d{7}[A-Z])$")


def _iso_to_bdns_date(iso_date: str | None) -> str | None:
    if not iso_date:
        return None
    s = iso_date.strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    return s


def _date_only(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    return m.group(1) if m else None


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def resolve_ccaa_from_nivel2(nivel1: str | None, nivel2: str | None) -> str | None:
    """Resolve 2-digit INE CCAA code from BDNS `nivel1` / `nivel2` strings."""
    if not nivel2:
        return None
    n1 = normalize_name(nivel1 or "")
    n2 = normalize_name(nivel2)
    if "AUTONOM" in n1 or "LOCAL" in n1 or not n1:
        for key, code in _CCAA_NIVEL2_MAP:
            if key in n2:
                return code
    return None


def resolve_bdns_region_id(ccaa_code: str) -> int | None:
    """Query BDNS `/api/regiones` to find the numeric NUTS2 ID for a CCAA code."""
    nuts2 = CCAA_TO_NUTS2.get(ccaa_code.strip().zfill(2))
    if not nuts2:
        return None
    try:
        tree, _ = fetch_json(f"{BDNS_BASE_URL}/regiones")
    except Exception:
        return None

    def _walk(nodes: list[dict[str, Any]]) -> int | None:
        for node in nodes:
            desc = str(node.get("descripcion") or "").upper()
            if desc.startswith(f"{nuts2} ") or desc.startswith(f"{nuts2}-"):
                return int(node["id"])
            res = _walk(node.get("children") or [])
            if res is not None:
                return res
        return None

    if isinstance(tree, list):
        return _walk(tree)
    return None


def parse_bdns_beneficiary(raw: str | None) -> dict[str, Any]:
    """
    Parse BDNS `beneficiario` string (e.g. `'G56800402 ASSOCIACIÓ...'` or `'***0456** PERSONA FISICA'`)
    into `{nif_raw, nif_norm, name, is_masked, is_person}`.
    """
    text = (raw or "").strip()
    if not text:
        return {"nif_raw": None, "nif_norm": None, "name": None, "is_masked": 1, "is_person": True}

    parts = text.split(None, 1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""

    if is_masked_nif(first):
        clean_name = None if (not rest or normalize_name(rest) in ("PERSONA FISICA", "BENEFICIARIO NO PUBLICABLE", "ANONIMO")) else rest
        return {
            "nif_raw": first,
            "nif_norm": None,
            "name": clean_name or text,
            "is_masked": 1,
            "is_person": True,
        }

    nif_norm = normalize_nif(first)
    if nif_norm:
        is_person = bool(_PERSON_NIF_RE.match(nif_norm))
        return {
            "nif_raw": first,
            "nif_norm": nif_norm,
            "name": rest or f"Beneficiario {nif_norm}",
            "is_masked": 0,
            "is_person": is_person,
        }

    if is_masked_nif(text) or "NO PUBLICABLE" in normalize_name(text):
        return {
            "nif_raw": None,
            "nif_norm": None,
            "name": text,
            "is_masked": 1,
            "is_person": True,
        }

    return {
        "nif_raw": None,
        "nif_norm": None,
        "name": text,
        "is_masked": 0,
        "is_person": False,
    }


def parse_bdns_concesiones(
    payload: dict[str, Any] | list[dict[str, Any]],
    *,
    since: str | None = None,
    until: str | None = None,
    ccaa_filter: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize BDNS `/concesiones/busqueda` JSON payload into subsidy records."""
    rows = payload.get("content", []) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise ValueError("Unexpected BDNS concesiones payload format (missing 'content' list)")

    ccaa_norm = ccaa_filter.strip().zfill(2) if ccaa_filter else None
    records: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        cod_concesion = str(row.get("codConcesion") or row.get("id") or "").strip()
        if not cod_concesion:
            continue

        granted_at = _date_only(row.get("fechaConcesion"))
        registered_at = _date_only(row.get("fechaAlta"))
        ref_date = granted_at or registered_at
        if since and ref_date and ref_date < since:
            continue
        if until and ref_date and ref_date > until:
            continue

        nivel1 = str(row.get("nivel1") or "").strip().upper()
        nivel2 = str(row.get("nivel2") or "").strip() or None
        nivel3 = str(row.get("nivel3") or "").strip() or None

        if nivel1 == "AUTONOMICA":
            scope = "ccaa"
        elif nivel1 == "LOCAL":
            scope = "local"
        else:
            scope = "state"

        ccaa_code = resolve_ccaa_from_nivel2(nivel1, nivel2)
        if ccaa_norm and ccaa_code != ccaa_norm:
            continue

        ben = parse_bdns_beneficiary(row.get("beneficiario"))
        num_conv = str(row.get("numeroConvocatoria") or row.get("idConvocatoria") or "").strip() or None
        org_name = nivel3 or nivel2 or "Administración Pública (BDNS)"
        title = str(row.get("convocatoria") or row.get("descripcion") or f"Subvención {cod_concesion}").strip()

        records.append(
            {
                "subsidy_id": f"sub:bdns:{cod_concesion}",
                "bdns_convocatoria_id": num_conv,
                "cod_concesion": cod_concesion,
                "source_scope": scope,
                "ccaa_code": ccaa_code,
                "organism_name": org_name,
                "organism_admin_level": "ccaa" if scope == "ccaa" else ("local" if scope == "local" else "age"),
                "beneficiary": ben,
                "title": title,
                "instrument": str(row.get("instrumento") or "").strip() or None,
                "amount": _to_float(row.get("importe")),
                "equivalent_aid": _to_float(row.get("ayudaEquivalente")),
                "granted_at": granted_at,
                "registered_at": registered_at,
                "regulatory_url": row.get("urlBR"),
                "source_url": f"https://www.infosubvenciones.es/bdnstrans/GE/es/concesiones?numConv={num_conv}" if num_conv else BDNS_BASE_URL,
            }
        )
    return records


def persist_subsidy_records(
    loader: InvestigationLoader,
    records: list[dict[str, Any]],
    *,
    source_id: str,
    run_id: str,
) -> tuple[int, int, int]:
    """Persist normalized subsidy records into `public_organisms`, `companies`/`people`, and `subsidies`."""
    read_count = 0
    upserted = 0
    skipped = 0

    with loader.con:
        for rec in records:
            read_count += 1
            try:
                org_id = loader.upsert_organism(
                    name=rec["organism_name"],
                    source_id=source_id,
                    ingestion_run_id=run_id,
                    dir3_code=rec.get("organism_dir3"),
                    nif=rec.get("organism_nif"),
                    admin_level=rec.get("organism_admin_level"),
                    ccaa_code=rec.get("ccaa_code"),
                    province_code=rec.get("province_code"),
                    municipality_code=rec.get("municipality_code"),
                    raw_ref=f"{source_id}:{rec.get('cod_concesion') or rec['subsidy_id']}",
                )

                ben = rec["beneficiary"]
                ben_comp_id: str | None = None
                ben_pers_id: str | None = None

                if ben.get("is_masked") or "NO PUBLICABLE" in normalize_name(ben.get("nif_raw") or "") or "NO PUBLICABLE" in normalize_name(ben.get("name") or ""):
                    # Keep beneficiary_person_id = None for anonymous / non-publicable entries or entries without a real unmasked name
                    raw_name = (ben.get("name") or "").strip()
                    name_u = normalize_name(raw_name)
                    nif_raw_u = normalize_name(ben.get("nif_raw") or "")
                    has_real_name = bool(
                        raw_name
                        and not is_masked_nif(raw_name)
                        and "NO PUBLICABLE" not in name_u
                        and "NO PUBLICABLE" not in nif_raw_u
                        and name_u not in ("PERSONA FISICA", "BENEFICIARIO", "ANONIMO", "PROTEGIDO")
                    )
                    if has_real_name:
                        masked_seed = f"{ben.get('nif_raw') or ''}|{name_u}"
                        ben_pers_id = loader.upsert_person(
                            person_id=f"pers:masked:{sha1_12(masked_seed)}",
                            full_name=raw_name,
                            dni_masked=ben.get("nif_raw"),
                            borme_persona_hash=None,
                            is_deanonymized=1,
                            deanonymized_method="native",
                            source_id=source_id,
                            ingestion_run_id=run_id,
                        )
                elif ben.get("is_person"):
                    ben_pers_id = loader.upsert_person(
                        full_name=ben.get("name"),
                        dni_masked=f"***{ben['nif_norm'][3:7]}**" if ben.get("nif_norm") else None,
                        source_id=source_id,
                        ingestion_run_id=run_id,
                    )
                elif ben.get("nif_norm") or ben.get("name"):
                    ben_comp_id = loader.upsert_company(
                        name=ben.get("name") or f"Empresa {ben['nif_norm']}",
                        nif=ben.get("nif_norm"),
                        province_code=rec.get("province_code"),
                        source_id=source_id,
                        ingestion_run_id=run_id,
                        raw_ref=f"{source_id}:{rec.get('cod_concesion') or rec['subsidy_id']}",
                    )

                loader.upsert_subsidy(
                    subsidy_id=rec["subsidy_id"],
                    bdns_convocatoria_id=rec.get("bdns_convocatoria_id"),
                    cod_concesion=rec.get("cod_concesion"),
                    source_scope=rec["source_scope"],
                    ccaa_code=rec.get("ccaa_code"),
                    territory_id=rec.get("territory_id"),
                    organism_id=org_id,
                    beneficiary_company_id=ben_comp_id,
                    beneficiary_person_id=ben_pers_id,
                    beneficiary_name_raw=ben.get("name"),
                    beneficiary_nif_raw=ben.get("nif_raw"),
                    is_masked_beneficiary=int(bool(ben.get("is_masked"))),
                    title=rec["title"],
                    instrument=rec.get("instrument"),
                    amount=rec.get("amount"),
                    equivalent_aid=rec.get("equivalent_aid"),
                    granted_at=rec.get("granted_at"),
                    registered_at=rec.get("registered_at"),
                    regulatory_url=rec.get("regulatory_url"),
                    source_url=rec.get("source_url"),
                    source_id=source_id,
                    ingestion_run_id=run_id,
                )
                upserted += 1
            except Exception as exc:
                skipped += 1
                log.warning("Skipped subsidy record %s: %s", rec.get("subsidy_id"), exc)

    return read_count, upserted, skipped


def ingest_bdns(
    loader: InvestigationLoader,
    *,
    ccaa: str | None = None,
    limit: int | None = 100,
    since: str | None = None,
    until: str | None = None,
    admin_levels: tuple[str, ...] = ("C", "A", "L"),
    from_local: Path | None = None,
) -> dict[str, Any]:
    """
    Ingest BDNS concessions across ESTATAL (`C`), AUTONOMICA (`A`), and LOCAL (`L`)
    (plus convocatorias lookup check) into `investigation.sqlite`.
    """
    source_id = "bdns_api"
    ccaa_norm = ccaa.strip().zfill(2) if ccaa else None
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / f"bdns_concesiones_{ccaa_norm or 'all'}.json")

    run_id = loader.start_run(
        source_id=source_id,
        pipeline_name="subsidies:bdns",
        raw_path=raw_path,
        meta={"ccaa": ccaa_norm, "limit": limit, "since": since, "until": until},
    )

    try:
        all_records: list[dict[str, Any]] = []
        raw_chunks: list[bytes] = []

        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
            raw_chunks.append(raw_bytes)
            payload = json.loads(raw_bytes.decode("utf-8-sig"))
            all_records.extend(
                parse_bdns_concesiones(payload, since=since, until=until, ccaa_filter=ccaa_norm)
            )
            if limit is not None:
                all_records = all_records[:limit]
        else:
            levels = ("A",) if ccaa_norm else admin_levels
            per_level = max(1, (limit or 100) // len(levels))
            region_id = resolve_bdns_region_id(ccaa_norm) if ccaa_norm else None

            # Also verify /convocatorias/busqueda endpoint health
            conv_params: dict[str, Any] = {"page": 0, "pageSize": min(5, per_level), "vpd": "GE"}
            conv_payload, _ = fetch_json(f"{BDNS_BASE_URL}/convocatorias/busqueda", params=conv_params)
            conv_total = conv_payload.get("totalElements") if isinstance(conv_payload, dict) else None
            log.info("BDNS convocatorias available: %s", conv_total)

            combined_raw: list[dict[str, Any]] = []
            for ta in levels:
                params: dict[str, Any] = {
                    "page": 0,
                    "pageSize": min(per_level, 1000),
                    "vpd": "GE",
                    "tipoAdministracion": ta,
                }
                if since:
                    params["fechaDesde"] = _iso_to_bdns_date(since)
                if until:
                    params["fechaHasta"] = _iso_to_bdns_date(until)
                if region_id is not None and ta == "A":
                    params["regiones"] = str(region_id)

                payload, chunk_bytes = fetch_json(f"{BDNS_BASE_URL}/concesiones/busqueda", params=params)
                raw_chunks.append(chunk_bytes)
                if isinstance(payload, dict):
                    combined_raw.extend(payload.get("content") or [])
                parsed = parse_bdns_concesiones(
                    payload,
                    since=since,
                    until=until,
                    ccaa_filter=None if region_id is not None else ccaa_norm,
                )
                all_records.extend(parsed)

            if limit is not None:
                all_records = all_records[:limit]
            out_bytes = json.dumps({"content": combined_raw}, ensure_ascii=False, indent=2).encode("utf-8")
            partial = raw_path.with_suffix(".json.part")
            partial.write_bytes(out_bytes)
            partial.replace(raw_path)

        digest = bytes_sha256(raw_path.read_bytes()) if raw_path.exists() else bytes_sha256(b"".join(raw_chunks))
        read_n, upserted_n, skipped_n = persist_subsidy_records(
            loader, all_records, source_id=source_id, run_id=run_id
        )
        loader.finish_run(
            run_id,
            records_read=read_n,
            records_upserted=upserted_n,
            records_skipped=skipped_n,
            raw_path=raw_path,
            raw_sha256=digest,
            coverage_status="full_direct",
        )
        return {
            "source_id": source_id,
            "run_id": run_id,
            "status": "success",
            "read": read_n,
            "upserted": upserted_n,
            "skipped": skipped_n,
            "raw_sha256": digest,
        }
    except Exception as exc:
        loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
        raise
