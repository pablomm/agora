"""
BORME Datos Abiertos ingestion (Section A XML/PDF via pypdf) and
`BquantFinance/licitaciones-espana` Parquet importer (`borme_empresas_pub.parquet`
and `borme_cargos_pub.parquet`).
"""

from __future__ import annotations

import io
import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from common.db_loader import InvestigationLoader
from common.normalize import (
    normalize_company_name,
    normalize_name,
    normalize_nif,
    sha1_12,
)
from common.paths import raw_dir

from ._http import HttpStatusError, bytes_sha256, fetch_and_cache, file_sha256, get_pypdf

log = logging.getLogger(__name__)

PIPELINE = "borme_boe"
BORME_SUMARIO_URL = "https://www.boe.es/datosabiertos/api/borme/sumario/{ymd}"
BORME_XML_URL = "https://www.boe.es/diario_borme/xml.php?id={borme_id}"

_ACT_HEADERS = (
    "Constitución",
    "Constitucion",
    "Nombramientos",
    "Ceses/Dimisiones",
    "Revocaciones",
    "Reelecciones",
    "Ampliación de capital",
    "Ampliacion de capital",
    "Reducción de capital",
    "Reduccion de capital",
    "Cambio de domicilio social",
    "Cambio de objeto social",
    "Cambio de denominación social",
    "Cambio de denominacion social",
    "Declaración de unipersonalidad",
    "Declaracion de unipersonalidad",
    "Pérdida del carácter de unipersonalidad",
    "Perdida del caracter de unipersonalidad",
    "Sociedad unipersonal",
    "Disolución",
    "Disolucion",
    "Extinción",
    "Extincion",
    "Situación concursal",
    "Situacion concursal",
    "Modificaciones estatutarias",
    "Adaptación de sociedad",
    "Adaptacion de sociedad",
    "Fusión por absorción",
    "Fusion por absorcion",
    "Escisión total",
    "Escision total",
    "Escisión parcial",
    "Escision parcial",
    "Transformación de sociedad",
    "Transformacion de sociedad",
    "Otros conceptos",
    "Datos registrales",
)

_ACT_SPLIT_RE = re.compile(
    r"(?<!\w)(" + "|".join(re.escape(h) for h in sorted(_ACT_HEADERS, key=len, reverse=True)) + r")\s*\.",
    re.IGNORECASE,
)

_ENTRY_HEADER_RE = re.compile(
    r"(?m)^\s*(\d{5,7})\s*-\s*([^\n]+?)\.\s*$"
)

_HOJA_RE = re.compile(
    r"\bH\s+([A-Z]{1,3}\s*[-/]?\s*\d+[A-Z0-9\-]*)",
    re.IGNORECASE,
)

_CAPITAL_RE = re.compile(
    r"(?:Resultante\s+Suscrito|Capital(?:\s+suscrito)?)\s*:\s*([\d.,]+)\s*Euros",
    re.IGNORECASE,
)

_DOMICILIO_RE = re.compile(
    r"Domicilio\s*:\s*(.+?)(?=\.\s*(?:Capital|Objeto|Comienzo|Declaración|Nombramientos|Ceses|Revocaciones|Datos\s+registrales|$)|$)",
    re.IGNORECASE | re.DOTALL,
)

_COMIENZO_RE = re.compile(
    r"Comienzo\s+de\s+operaciones\s*:\s*(\d{1,2})\.(\d{1,2})\.(\d{2,4})",
    re.IGNORECASE,
)

_REG_DATE_RE = re.compile(
    r"\((\d{1,2})\.(\d{1,2})\.(\d{2,4})\)\s*\.?\s*$"
)

_ROLE_ITEM_RE = re.compile(
    r"([A-ZÁÉÍÓÚÜÑa-záéíóúüñ0-9./\- ]{2,45}?)\s*:\s*([^:]+?)(?=\.\s+[A-ZÁÉÍÓÚÜÑa-záéíóúüñ0-9./\- ]{2,45}?\s*:|\.\s*$|$)"
)


def _as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    if isinstance(val, list):
        return val
    return [val]


def _clean_ws(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def _parse_spanish_number(raw: str | None) -> float | None:
    if not raw:
        return None
    s = raw.strip()
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def _parse_borme_short_date(day_s: str, month_s: str, year_s: str) -> str | None:
    try:
        d = int(day_s)
        m = int(month_s)
        y = int(year_s)
        if y < 100:
            y += 2000 if y <= 50 else 1900
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def _province_from_borme_id(borme_id: str | None) -> str | None:
    if not borme_id:
        return None
    base = borme_id.replace(".pdf", "")
    m = re.search(r"BORME-[ABC]-\d{4}-\d+-(\d{2})$", base, re.IGNORECASE)
    if m:
        prov = m.group(1)
        if "01" <= prov <= "52":
            return prov
    return None


def borme_pdf_url_from_filename(pdf_filename: str, borme_date: str | None = None) -> str:
    """Build official boe.es BORME PDF URL when `borme_date` (YYYY-MM-DD) is known, else xml/txt URL."""
    base = Path(pdf_filename).name
    stem = base[:-4] if base.lower().endswith(".pdf") else base
    if borme_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", borme_date):
        y, m, d = borme_date.split("-")
        return f"https://www.boe.es/borme/dias/{y}/{m}/{d}/pdfs/{stem}.pdf"
    return f"https://www.boe.es/diario_borme/xml.php?id={stem}"


def _parse_officer_block(block_text: str, action_type: str) -> list[dict[str, Any]]:
    """Parse `<Role>: <Person1>; <Person2>.` segments inside an officer act block."""
    cleaned = _clean_ws(block_text)
    if not cleaned:
        return []
    if not cleaned.endswith("."):
        cleaned += "."

    officers: list[dict[str, Any]] = []
    # Split cleanly at `. <Role>:` boundaries
    for m in _ROLE_ITEM_RE.finditer(cleaned):
        role = _clean_ws(m.group(1)).rstrip(".")
        names_blob = _clean_ws(m.group(2)).rstrip(".")
        if not role or not names_blob:
            continue
        for person_raw in names_blob.split(";"):
            person = _clean_ws(person_raw).rstrip(".,;:")
            if not person or len(person) < 3:
                continue
            officers.append(
                {
                    "role": role,
                    "person_name": person,
                    "action_type": action_type,
                    "is_active_inferred": 1 if action_type == "nombramiento" else 0,
                }
            )
    return officers


def parse_borme_entry(
    num_entrada: str,
    company_name_raw: str,
    body_text: str,
    *,
    borme_id: str | None = None,
    province_code: str | None = None,
    borme_date: str | None = None,
    source_url: str | None = None,
) -> dict[str, Any]:
    """Parse a single BORME Section A entry into structured company, act, and officer records."""
    company_name = _clean_ws(company_name_raw).rstrip(".")
    body = _clean_ws(body_text)
    prov = province_code or _province_from_borme_id(borme_id)

    # Split body into (act_header, act_content) slices
    matches = list(_ACT_SPLIT_RE.finditer(body))
    sections: list[tuple[str, str]] = []
    for i, m in enumerate(matches):
        hdr = m.group(1)
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        sections.append((hdr, body[start:end].strip()))

    status = "unknown"
    domicilio: str | None = None
    capital_euros: float | None = None
    constitution_date: str | None = None
    hoja_registral: str | None = None
    reg_date: str | None = None
    officers: list[dict[str, Any]] = []
    event_types: list[str] = []

    for hdr, content in sections:
        hdr_norm = normalize_name(hdr)
        if hdr_norm == "CONSTITUCION":
            status = "active"
            event_types.append("constitucion")
            cm = _COMIENZO_RE.search(content)
            if cm:
                constitution_date = _parse_borme_short_date(cm.group(1), cm.group(2), cm.group(3))
            dm = _DOMICILIO_RE.search(content)
            if dm:
                domicilio = _clean_ws(dm.group(1)).rstrip(".")
            km = _CAPITAL_RE.search(content)
            if km:
                capital_euros = _parse_spanish_number(km.group(1))
        elif "DOMICILIO" in hdr_norm:
            dm = _DOMICILIO_RE.search(hdr + ": " + content) if ":" not in content else _DOMICILIO_RE.search(content)
            if dm:
                domicilio = _clean_ws(dm.group(1)).rstrip(".")
            else:
                dom = _clean_ws(content).rstrip(".")
                if dom:
                    domicilio = dom
        elif "CAPITAL" in hdr_norm:
            km = _CAPITAL_RE.search(content)
            if km:
                capital_euros = _parse_spanish_number(km.group(1))
            event_types.append("capital")
        elif hdr_norm in ("DISOLUCION", "EXTINCION"):
            status = "dissolved"
            event_types.append("disolucion")
        elif "CONCURSAL" in hdr_norm:
            status = "insolvent"
            event_types.append("concurso")
        elif hdr_norm in ("NOMBRAMIENTOS", "REELECCIONES"):
            if status == "unknown":
                status = "active"
            event_types.append("nombramiento")
            officers.extend(_parse_officer_block(content, "nombramiento"))
        elif hdr_norm in ("CESES DIMISIONES", "CESES/DIMISIONES"):
            event_types.append("cese")
            officers.extend(_parse_officer_block(content, "cese"))
        elif hdr_norm == "REVOCACIONES":
            event_types.append("revocacion")
            officers.extend(_parse_officer_block(content, "revocacion"))
        elif hdr_norm == "DATOS REGISTRALES":
            hm = _HOJA_RE.search(content)
            if hm:
                hoja_registral = _clean_ws(hm.group(1)).upper()
            rm = _REG_DATE_RE.search(content)
            if rm:
                reg_date = _parse_borme_short_date(rm.group(1), rm.group(2), rm.group(3))

    # Fallback scans if `Datos registrales` wasn't matched as header
    if not hoja_registral:
        hm = _HOJA_RE.search(body)
        if hm:
            hoja_registral = _clean_ws(hm.group(1)).upper()
    if not domicilio:
        dm = _DOMICILIO_RE.search(body)
        if dm:
            domicilio = _clean_ws(dm.group(1)).rstrip(".")
    if capital_euros is None:
        km = _CAPITAL_RE.search(body)
        if km:
            capital_euros = _parse_spanish_number(km.group(1))

    if not constitution_date and "constitucion" in event_types and reg_date:
        constitution_date = reg_date

    # Also detect inline Disolución/Concurso outside headers
    body_norm = normalize_name(body)
    if status == "unknown":
        if "SITUACION CONCURSAL" in body_norm or "DECLARACION DE CONCURSO" in body_norm:
            status = "insolvent"
        elif "DISOLUCION" in body_norm or "EXTINCION" in body_norm:
            status = "dissolved"

    primary_event_type = event_types[0] if event_types else "acto_mercantil"
    pdf_stem = (borme_id or "BORME").replace(".pdf", "")
    return {
        "num_entrada": str(num_entrada).strip(),
        "borme_id": pdf_stem,
        "event_id": f"borme:{pdf_stem}:{str(num_entrada).strip()}",
        "company_name": company_name,
        "company_name_norm": normalize_company_name(company_name) or normalize_name(company_name),
        "borme_hoja_registral": hoja_registral,
        "province_code": prov,
        "domicilio": domicilio,
        "constitution_date": constitution_date,
        "capital_euros": capital_euros,
        "status": status,
        "borme_date": borme_date or reg_date or date.today().isoformat(),
        "event_type": primary_event_type,
        "summary_text": body[:4000],
        "source_url": source_url or f"https://www.boe.es/diario_borme/xml.php?id={pdf_stem}",
        "officers": officers,
    }


def parse_borme_sumario_json(payload: dict[str, Any] | bytes | str) -> list[dict[str, Any]]:
    """Parse BORME `/borme/sumario/{YYYYMMDD}` JSON response for Section A items."""
    data = json.loads(payload) if isinstance(payload, (bytes, str)) else payload
    status = data.get("status")
    if isinstance(status, dict) and str(status.get("code", "200")) not in ("200", "ok"):
        raise ValueError(f"BORME sumario returned error status: {status}")

    sumario = (data.get("data") or {}).get("sumario")
    if not isinstance(sumario, dict):
        raise ValueError("Malformed BORME sumario JSON: missing data.sumario")

    metadatos = sumario.get("metadatos") or {}
    raw_pub = str(metadatos.get("fecha_publicacion") or "").strip()
    if re.fullmatch(r"\d{8}", raw_pub):
        pub_date = f"{raw_pub[:4]}-{raw_pub[4:6]}-{raw_pub[6:8]}"
    else:
        pub_date = raw_pub or date.today().isoformat()

    items_out: list[dict[str, Any]] = []
    for diario in _as_list(sumario.get("diario")):
        if not isinstance(diario, dict):
            continue
        for sec in _as_list(diario.get("seccion")):
            if not isinstance(sec, dict):
                continue
            sec_code = str(sec.get("codigo") or "").strip().upper()
            if sec_code != "A":
                continue
            for item in _as_list(sec.get("item")):
                if not isinstance(item, dict):
                    continue
                borme_id = (item.get("identificador") or "").strip()
                if not borme_id:
                    continue
                url_pdf = item.get("url_pdf")
                pdf_url = url_pdf.get("texto") if isinstance(url_pdf, dict) else url_pdf
                xml_url = item.get("url_xml") or BORME_XML_URL.format(borme_id=borme_id)
                items_out.append(
                    {
                        "borme_id": borme_id,
                        "province_name": (item.get("titulo") or "").strip() or None,
                        "province_code": _province_from_borme_id(borme_id),
                        "borme_date": pub_date,
                        "url_pdf": pdf_url,
                        "url_xml": xml_url,
                        "url_html": item.get("url_html"),
                    }
                )
    return items_out


def parse_borme_section_a_xml(
    xml_bytes: bytes | str,
    *,
    borme_id: str | None = None,
    province_code: str | None = None,
    borme_date: str | None = None,
    source_url: str | None = None,
) -> list[dict[str, Any]]:
    """Parse BORME Section A XML (`xml.php?id=BORME-A-...`) into structured entry dicts."""
    text = xml_bytes.decode("utf-8", errors="replace") if isinstance(xml_bytes, bytes) else xml_bytes
    if text.lstrip()[:200].lower().startswith(("<!doctype html", "<html")):
        raise ValueError("BORME XML endpoint returned HTML instead of XML")
    root = ET.fromstring(text)

    meta = root.find("metadatos")
    doc_id = borme_id or _clean_ws(meta.findtext("identificador") if meta is not None else None) or None
    fecha_pub = _clean_ws(meta.findtext("fecha_publicacion") if meta is not None else None)
    pub_date = borme_date
    if not pub_date and re.fullmatch(r"\d{8}", fecha_pub):
        pub_date = f"{fecha_pub[:4]}-{fecha_pub[4:6]}-{fecha_pub[6:8]}"
    pdf_url = _clean_ws(meta.findtext("url_pdf") if meta is not None else None) or source_url

    entries: list[dict[str, Any]] = []
    texto_el = root.find("texto")
    if texto_el is None:
        return entries

    current_num: str | None = None
    current_company: str | None = None
    current_body_parts: list[str] = []

    def _flush() -> None:
        if current_num and current_company and current_body_parts:
            entries.append(
                parse_borme_entry(
                    current_num,
                    current_company,
                    " ".join(current_body_parts),
                    borme_id=doc_id,
                    province_code=province_code,
                    borme_date=pub_date,
                    source_url=pdf_url,
                )
            )

    for p in texto_el.findall("p"):
        cls = (p.get("class") or "").strip().lower()
        ptxt = _clean_ws("".join(p.itertext()))
        if not ptxt:
            continue
        if cls == "articulo":
            _flush()
            current_body_parts = []
            m = re.match(r"^(\d{4,8})\s*-\s*(.+?)\.?$", ptxt)
            if m:
                current_num = m.group(1)
                current_company = m.group(2)
            else:
                current_num = None
                current_company = None
        elif current_num is not None:
            current_body_parts.append(ptxt)

    _flush()
    return entries


def parse_borme_section_a_text(
    text: str,
    *,
    borme_id: str | None = None,
    province_code: str | None = None,
    borme_date: str | None = None,
    source_url: str | None = None,
) -> list[dict[str, Any]]:
    """Parse extracted text from a BORME Section A PDF into structured entry dicts."""
    lines = [ln.strip() for ln in text.splitlines()]
    # Join wrapped company headers or strip page headers/footers like "BOLETÍN OFICIAL DEL REGISTRO MERCANTIL"
    cleaned_lines: list[str] = []
    for ln in lines:
        if not ln:
            continue
        up = normalize_name(ln)
        if up.startswith("BOLETIN OFICIAL DEL REGISTRO MERCANTIL"):
            continue
        if up.startswith("NUM.") and "PAG." in up:
            continue
        if up.startswith("CVE:") or up.startswith("VERIFICABLE EN"):
            continue
        cleaned_lines.append(ln)

    joined = "\n".join(cleaned_lines)
    matches = list(_ENTRY_HEADER_RE.finditer(joined))
    entries: list[dict[str, Any]] = []
    for idx, m in enumerate(matches):
        num = m.group(1)
        comp = m.group(2)
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(joined)
        body = joined[start:end].strip()
        if not body:
            continue
        entries.append(
            parse_borme_entry(
                num,
                comp,
                body,
                borme_id=borme_id,
                province_code=province_code,
                borme_date=borme_date,
                source_url=source_url,
            )
        )
    return entries


def parse_borme_section_a_pdf(
    pdf_source: bytes | Path,
    *,
    borme_id: str | None = None,
    province_code: str | None = None,
    borme_date: str | None = None,
    source_url: str | None = None,
) -> list[dict[str, Any]]:
    """Extract text via `pypdf` from a BORME Section A PDF and parse its entries."""
    pypdf = get_pypdf()
    if isinstance(pdf_source, Path):
        reader = pypdf.PdfReader(str(pdf_source))
        doc_id = borme_id or pdf_source.stem
    else:
        reader = pypdf.PdfReader(io.BytesIO(pdf_source))
        doc_id = borme_id

    page_texts: list[str] = []
    for page in reader.pages:
        txt = page.extract_text() or ""
        if txt.strip():
            page_texts.append(txt)
    full_text = "\n".join(page_texts)
    return parse_borme_section_a_text(
        full_text,
        borme_id=doc_id,
        province_code=province_code,
        borme_date=borme_date,
        source_url=source_url,
    )


_CORP_NAME_RE = re.compile(
    r"(?:\bS\.?\s*[LA]\.?(?:\s*U\.?|\s*P\.?|\s*L\.?)?|\bSOCIEDAD\s+(?:LIMITADA|ANONIMA|COOPERATIVA)|"
    r"\bSLP|\bSLU|\bSAU|\bSLL|\bAIE|\bUTE|\bFUNDACION\b|\bASOCIACION\b)\s*$",
    re.IGNORECASE,
)


def _is_corporate_entity_name(name: str) -> bool:
    norm = normalize_name(name)
    if not norm:
        return False
    return bool(_CORP_NAME_RE.search(norm))


def _persist_borme_entries(
    loader: InvestigationLoader,
    entries: list[dict[str, Any]],
    *,
    source_id: str,
    run_id: str,
) -> tuple[int, int]:
    upserted = 0
    skipped = 0
    for entry in entries:
        try:
            comp_id = loader.upsert_company(
                name=entry["company_name"],
                source_id=source_id,
                ingestion_run_id=run_id,
                borme_hoja_registral=entry.get("borme_hoja_registral"),
                province_code=entry.get("province_code"),
                domicilio=entry.get("domicilio"),
                constitution_date=entry.get("constitution_date"),
                capital_euros=entry.get("capital_euros"),
                status=entry.get("status") or "unknown",
                raw_ref=entry["event_id"],
            )
            terr_id = loader.resolve_territory_id(province_code=entry.get("province_code"))
            ev_id = loader.upsert_boe_event(
                event_id=entry["event_id"],
                gazette="BORME",
                section="A",
                published_at=entry["borme_date"],
                boe_id=entry["borme_id"],
                title=f"{entry['company_name']} — {entry['event_type']}",
                department_name=f"Registro Mercantil ({entry.get('province_code') or 'ES'})",
                territory_id=terr_id,
                event_type=entry["event_type"],
                summary_text=entry.get("summary_text"),
                source_url=entry["source_url"],
                source_id=source_id,
                ingestion_run_id=run_id,
            )
            loader.upsert_alias(
                entity_kind="company",
                entity_id=comp_id,
                alias_name=entry["company_name"],
                source_id=source_id,
                identifier_type="borme_event",
                identifier_value=ev_id,
            )
            for off in entry.get("officers") or []:
                if _is_corporate_entity_name(off["person_name"]):
                    continue
                pid = loader.upsert_person(
                    source_id=source_id,
                    ingestion_run_id=run_id,
                    full_name=off["person_name"],
                    is_deanonymized=1,
                    deanonymized_method="native",
                )
                loader.upsert_company_role(
                    company_id=comp_id,
                    person_id=pid,
                    role=off["role"],
                    action_type=off["action_type"],
                    source_id=source_id,
                    ingestion_run_id=run_id,
                    borme_date=entry["borme_date"],
                    boe_event_id=ev_id,
                    is_active_inferred=off["is_active_inferred"],
                )
            upserted += 1
        except Exception as exc:
            skipped += 1
            log.warning("Skipped BORME entry %s: %s", entry.get("event_id"), exc)
    return upserted, skipped


def _iter_dates(days: int, since: str | None, until: str | None) -> list[date]:
    end_d = datetime.strptime(until, "%Y-%m-%d").date() if until else date.today()
    start_d = datetime.strptime(since, "%Y-%m-%d").date() if since else (end_d - timedelta(days=max(days - 1, 0)))
    if start_d > end_d:
        start_d, end_d = end_d, start_d
    out: list[date] = []
    cur = end_d
    while cur >= start_d:
        out.append(cur)
        cur -= timedelta(days=1)
    return out


def ingest_borme_live(
    db_path: Path | str | None = None,
    *,
    days: int = 3,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
    prefer_pdf: bool = False,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    Ingest live BORME Datos Abiertos Section A acts (XML primary, PDF via pypdf fallback/option)
    into `companies`, `people`, `company_roles`, and `boe_events`.
    """
    dates = _iter_dates(days, since, until)
    today_dir = raw_dir(PIPELINE, date.today().isoformat())

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id="borme_api",
            pipeline_name=PIPELINE,
            raw_path=today_dir,
            meta={"dates": [d.isoformat() for d in dates], "limit": limit},
        )
        read_count = 0
        upserted = 0
        skipped = 0
        fetched_dates: list[str] = []
        last_sha: str | None = None

        try:
            all_entries: list[dict[str, Any]] = []
            for d in dates:
                ymd = d.strftime("%Y%m%d")
                sum_url = BORME_SUMARIO_URL.format(ymd=ymd)
                sum_path = today_dir / f"borme_sumario_{ymd}.json"
                try:
                    raw_bytes = fetch_and_cache(
                        sum_url,
                        sum_path,
                        accept="application/json",
                        refresh=refresh,
                    )
                    last_sha = bytes_sha256(raw_bytes)
                    items = parse_borme_sumario_json(raw_bytes)
                    fetched_dates.append(d.isoformat())
                except HttpStatusError as exc:
                    if exc.status_code == 404:
                        log.info("No BORME sumario published for %s (HTTP 404)", ymd)
                        continue
                    raise

                for item in items:
                    if limit and len(all_entries) >= limit:
                        break
                    bid = item["borme_id"]
                    prov = item.get("province_code")
                    bdate = item["borme_date"]
                    entries: list[dict[str, Any]] = []

                    if prefer_pdf and item.get("url_pdf"):
                        pdf_path = today_dir / f"{bid}.pdf"
                        pdf_bytes = fetch_and_cache(
                            item["url_pdf"],
                            pdf_path,
                            accept="application/pdf",
                            refresh=refresh,
                        )
                        entries = parse_borme_section_a_pdf(
                            pdf_bytes,
                            borme_id=bid,
                            province_code=prov,
                            borme_date=bdate,
                            source_url=item["url_pdf"],
                        )
                    else:
                        xml_url = item.get("url_xml") or BORME_XML_URL.format(borme_id=bid)
                        xml_path = today_dir / f"{bid}.xml"
                        try:
                            xml_bytes = fetch_and_cache(
                                xml_url,
                                xml_path,
                                accept="application/xml,text/xml",
                                refresh=refresh,
                            )
                            entries = parse_borme_section_a_xml(
                                xml_bytes,
                                borme_id=bid,
                                province_code=prov,
                                borme_date=bdate,
                                source_url=item.get("url_pdf") or xml_url,
                            )
                        except HttpStatusError as exc:
                            if exc.status_code == 404 and item.get("url_pdf"):
                                pdf_path = today_dir / f"{bid}.pdf"
                                pdf_bytes = fetch_and_cache(
                                    item["url_pdf"],
                                    pdf_path,
                                    accept="application/pdf",
                                    refresh=refresh,
                                )
                                entries = parse_borme_section_a_pdf(
                                    pdf_bytes,
                                    borme_id=bid,
                                    province_code=prov,
                                    borme_date=bdate,
                                    source_url=item["url_pdf"],
                                )
                            else:
                                raise

                    all_entries.extend(entries)

                if limit and len(all_entries) >= limit:
                    break

            subset = all_entries[:limit] if limit else all_entries
            read_count = len(subset)
            with loader.con:
                upserted, skipped = _persist_borme_entries(
                    loader,
                    subset,
                    source_id="borme_api",
                    run_id=run_id,
                )

            loader.finish_run(
                run_id,
                records_read=read_count,
                records_upserted=upserted,
                records_skipped=skipped,
                raw_sha256=last_sha,
                meta={"fetched_dates": fetched_dates},
                coverage_status="full_direct",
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
        "source_id": "borme_api",
        "run_id": run_id,
        "dates": fetched_dates,
        "read": read_count,
        "upserted": upserted,
        "skipped": skipped,
    }


def _pick_col(row: dict[str, Any], *names: str) -> Any:
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n]
    return None


def _normalize_action_type(raw: str | None) -> tuple[str, int]:
    norm = normalize_name(raw or "")
    if any(k in norm for k in ("CESE", "DIMIS", "BAJA")):
        return "cese", 0
    if "REVOC" in norm:
        return "revocacion", 0
    return "nombramiento", 1


def ingest_borme_parquet(
    db_path: Path | str | None = None,
    *,
    empresas_path: Path | str | None = None,
    cargos_path: Path | str | None = None,
    parquet_dir: Path | str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """
    Import `BquantFinance/licitaciones-espana` `borme_empresas_pub.parquet` and/or
    `borme_cargos_pub.parquet` into `companies`, `people` (hashed or named),
    `company_roles`, and `boe_events`.
    """
    e_path = Path(empresas_path) if empresas_path else None
    c_path = Path(cargos_path) if cargos_path else None
    if parquet_dir is not None:
        pdir = Path(parquet_dir)
        if pdir.is_file():
            if "cargo" in pdir.name.lower():
                c_path = pdir
            else:
                e_path = pdir
        else:
            if e_path is None and (pdir / "borme_empresas_pub.parquet").exists():
                e_path = pdir / "borme_empresas_pub.parquet"
            if c_path is None and (pdir / "borme_cargos_pub.parquet").exists():
                c_path = pdir / "borme_cargos_pub.parquet"

    if e_path is None and c_path is None:
        raise FileNotFoundError("No borme_empresas_pub.parquet or borme_cargos_pub.parquet provided")
    if e_path is not None and not e_path.exists():
        raise FileNotFoundError(f"BORME empresas parquet not found: {e_path}")
    if c_path is not None and not c_path.exists():
        raise FileNotFoundError(f"BORME cargos parquet not found: {c_path}")

    ref_path = c_path or e_path
    assert ref_path is not None
    digest = file_sha256(ref_path)

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id="borme_bquant",
            pipeline_name=PIPELINE,
            raw_path=ref_path,
            raw_sha256=digest,
            meta={
                "empresas_path": str(e_path) if e_path else None,
                "cargos_path": str(c_path) if c_path else None,
            },
        )
        read_count = 0
        upserted = 0
        skipped = 0

        try:
            company_cache: dict[str, str] = {}

            with loader.con:
                if e_path is not None:
                    tbl = pq.read_table(e_path)
                    rows = tbl.to_pylist()
                    if limit is not None:
                        rows = rows[:limit]
                    for row in rows:
                        read_count += 1
                        name = _pick_col(row, "empresa", "empresa_norm", "nombre", "razon_social")
                        if not name:
                            skipped += 1
                            continue
                        nif = normalize_nif(_pick_col(row, "nif", "cif"))
                        prov = _pick_col(row, "provincia", "province_code", "cod_prov")
                        if prov is not None:
                            prov = str(prov).strip().zfill(2)
                        hoja = _pick_col(row, "hoja", "hoja_registral", "borme_hoja_registral")
                        dom = _pick_col(row, "domicilio", "direccion")
                        cdate = _pick_col(row, "fecha_constitucion", "constitution_date")
                        cap_raw = _pick_col(row, "capital", "capital_euros")
                        cap = float(cap_raw) if cap_raw is not None else None
                        st_raw = normalize_name(str(_pick_col(row, "estado", "status") or ""))
                        status = (
                            "dissolved"
                            if "DISOL" in st_raw or "EXTIN" in st_raw
                            else "insolvent"
                            if "CONCUR" in st_raw
                            else "active"
                            if "ACTI" in st_raw or cdate
                            else "unknown"
                        )
                        cid = loader.upsert_company(
                            name=str(name),
                            source_id="borme_bquant",
                            ingestion_run_id=run_id,
                            nif=nif,
                            borme_hoja_registral=str(hoja).strip() if hoja else None,
                            province_code=prov,
                            domicilio=str(dom) if dom else None,
                            constitution_date=str(cdate)[:10] if cdate else None,
                            capital_euros=cap,
                            status=status,
                            raw_ref=str(_pick_col(row, "pdf_filename", "borme_id") or e_path.name),
                        )
                        norm_k = normalize_company_name(str(name)) or normalize_name(str(name))
                        company_cache[norm_k] = cid
                        upserted += 1

                if c_path is not None:
                    tbl = pq.read_table(c_path)
                    rows = tbl.to_pylist()
                    if limit is not None:
                        rows = rows[:limit]
                    for row in rows:
                        read_count += 1
                        comp_name = _pick_col(row, "empresa", "empresa_norm", "razon_social")
                        if not comp_name:
                            skipped += 1
                            continue
                        nif = normalize_nif(_pick_col(row, "nif", "cif"))
                        pdf_filename = _pick_col(row, "pdf_filename", "borme_id")
                        prov = _pick_col(row, "provincia", "province_code", "cod_prov")
                        if prov is not None:
                            prov = str(prov).strip().zfill(2)
                        elif pdf_filename:
                            prov = _province_from_borme_id(str(pdf_filename))
                        hoja = _pick_col(row, "hoja", "hoja_registral", "borme_hoja_registral")

                        norm_k = normalize_company_name(str(comp_name)) or normalize_name(str(comp_name))
                        if nif:
                            cid = loader.upsert_company(
                                name=str(comp_name),
                                source_id="borme_bquant",
                                ingestion_run_id=run_id,
                                nif=nif,
                                borme_hoja_registral=str(hoja).strip() if hoja else None,
                                province_code=prov,
                            )
                            company_cache[norm_k] = cid
                        elif norm_k in company_cache and not hoja:
                            cid = company_cache[norm_k]
                        else:
                            cid = loader.upsert_company(
                                name=str(comp_name),
                                source_id="borme_bquant",
                                ingestion_run_id=run_id,
                                borme_hoja_registral=str(hoja).strip() if hoja else None,
                                province_code=prov,
                            )
                            company_cache[norm_k] = cid

                        borme_date_raw = _pick_col(row, "fecha", "borme_date", "fecha_acto", "fecha_publicacion")
                        borme_date = str(borme_date_raw)[:10] if borme_date_raw else date.today().isoformat()
                        num_entrada = _pick_col(row, "num_entrada", "entrada")
                        cargo = str(_pick_col(row, "cargo", "role") or "Cargo")
                        tipo_acto_raw = _pick_col(row, "tipo_acto", "action_type", "acto")
                        action_type, is_active = _normalize_action_type(str(tipo_acto_raw) if tipo_acto_raw else None)

                        boe_event_id: str | None = None
                        if pdf_filename:
                            pdf_name = Path(str(pdf_filename)).name
                            stem = pdf_name[:-4] if pdf_name.lower().endswith(".pdf") else pdf_name
                            ent = str(num_entrada).strip() if num_entrada is not None else sha1_12(f"{stem}|{comp_name}|{cargo}")
                            ev_id = f"borme:{stem}:{ent}"
                            ev_url = borme_pdf_url_from_filename(pdf_name, borme_date)
                            terr_id = loader.resolve_territory_id(province_code=prov)
                            boe_event_id = loader.upsert_boe_event(
                                event_id=ev_id,
                                gazette="BORME",
                                section="A",
                                published_at=borme_date,
                                boe_id=stem,
                                title=f"{comp_name} — {tipo_acto_raw or action_type}",
                                department_name=f"Registro Mercantil ({prov or 'ES'})",
                                territory_id=terr_id,
                                event_type=action_type,
                                summary_text=f"pdf:{pdf_name} num_entrada:{ent} cargo:{cargo}",
                                source_url=ev_url,
                                source_id="borme_bquant",
                                ingestion_run_id=run_id,
                            )

                        full_name = _pick_col(row, "persona", "nombre_persona", "full_name")
                        persona_hash = _pick_col(row, "persona_hash", "borme_persona_hash")
                        if not full_name and not persona_hash:
                            skipped += 1
                            continue

                        pid = loader.upsert_person(
                            source_id="borme_bquant",
                            ingestion_run_id=run_id,
                            full_name=str(full_name) if full_name else None,
                            borme_persona_hash=str(persona_hash).strip().lower() if persona_hash else None,
                            is_deanonymized=1 if full_name else 0,
                            deanonymized_method="native" if full_name else "unresolved",
                        )
                        loader.upsert_company_role(
                            company_id=cid,
                            person_id=pid,
                            role=cargo,
                            action_type=action_type,
                            source_id="borme_bquant",
                            ingestion_run_id=run_id,
                            borme_date=borme_date,
                            boe_event_id=boe_event_id,
                            is_active_inferred=is_active,
                        )
                        upserted += 1

            loader.finish_run(
                run_id,
                records_read=read_count,
                records_upserted=upserted,
                records_skipped=skipped,
                coverage_status="full_direct",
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
        "source_id": "borme_bquant",
        "run_id": run_id,
        "read": read_count,
        "upserted": upserted,
        "skipped": skipped,
    }
