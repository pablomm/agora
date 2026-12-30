"""
BOE Datos Abiertos ingestion (`boe_events`).

Fetches daily BOE summaries (`https://www.boe.es/datosabiertos/api/boe/sumario/{YYYYMMDD}`)
with `Accept: application/json` and document XML (`https://www.boe.es/diario_boe/xml.php?id={BOE-A-...}`),
parsing Sections `2A`/`II.A` (Nombramientos), `3`/`III` (Subvenciones/Convenios), and
`5A`/`V.A` (Contratación) into `boe_events`, resolving `organism_id` and `territory_id`.
"""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from common.db_loader import InvestigationLoader
from common.normalize import normalize_name
from common.paths import raw_dir

from ._http import HttpStatusError, bytes_sha256, fetch_and_cache

log = logging.getLogger(__name__)

PIPELINE = "borme_boe"
BOE_SUMARIO_URL = "https://www.boe.es/datosabiertos/api/boe/sumario/{ymd}"
BOE_XML_URL = "https://www.boe.es/diario_boe/xml.php?id={boe_id}"

TARGET_SECTION_CODES = {"2A", "II.A", "3", "III", "5A", "V.A"}


def _as_list(val: Any) -> list[Any]:
    if val is None:
        return []
    if isinstance(val, list):
        return val
    return [val]


def _classify_boe_event(section_code: str, title: str, epigrafe: str | None = None) -> str:
    sec = section_code.upper().strip()
    txt = normalize_name(f"{epigrafe or ''} {title}")
    if sec in ("2A", "II.A"):
        if any(tok in txt for tok in ("CESE", "DIMISION", "RENUNCIA", "JUBILACION")):
            return "cese"
        return "nombramiento"
    if sec in ("5A", "V.A"):
        return "contratacion"
    if sec in ("3", "III"):
        if any(tok in txt for tok in ("SUBVENCION", "AYUDA", "BECA", "FINANCIACION")):
            return "subvencion"
        if "CONVENIO" in txt:
            return "convenio"
        return "disposicion"
    return "disposicion"


def _normalize_section_code(code: str | None) -> str:
    c = (code or "").strip().upper()
    mapping = {
        "II.A": "2A",
        "2A": "2A",
        "III": "3",
        "3": "3",
        "V.A": "5A",
        "5A": "5A",
    }
    return mapping.get(c, c)


def parse_boe_sumario_json(payload: dict[str, Any] | bytes | str) -> list[dict[str, Any]]:
    """
    Parse a BOE Datos Abiertos `/boe/sumario/{YYYYMMDD}` JSON response into
    normalized event dicts for Sections `2A`, `3`, and `5A`.
    """
    if isinstance(payload, (bytes, str)):
        data = json.loads(payload)
    else:
        data = payload

    status = data.get("status")
    if isinstance(status, dict) and str(status.get("code", "200")) not in ("200", "ok"):
        raise ValueError(f"BOE sumario returned error status: {status}")

    sumario = (data.get("data") or {}).get("sumario")
    if not isinstance(sumario, dict):
        raise ValueError("Malformed BOE sumario JSON: missing data.sumario")

    metadatos = sumario.get("metadatos") or {}
    raw_pub = str(metadatos.get("fecha_publicacion") or "").strip()
    if re.fullmatch(r"\d{8}", raw_pub):
        default_pub_date = f"{raw_pub[:4]}-{raw_pub[4:6]}-{raw_pub[6:8]}"
    else:
        default_pub_date = raw_pub or date.today().isoformat()

    events: list[dict[str, Any]] = []
    for diario in _as_list(sumario.get("diario")):
        if not isinstance(diario, dict):
            continue
        for sec in _as_list(diario.get("seccion")):
            if not isinstance(sec, dict):
                continue
            raw_code = str(sec.get("codigo") or "").strip()
            sec_code = _normalize_section_code(raw_code)
            if sec_code not in ("2A", "3", "5A"):
                continue

            for dept in _as_list(sec.get("departamento")):
                if not isinstance(dept, dict):
                    continue
                dept_name = (dept.get("nombre") or "").strip() or None

                def _emit_item(item: dict[str, Any], epig_name: str | None) -> None:
                    boe_id = (item.get("identificador") or "").strip()
                    titulo = (item.get("titulo") or "").strip()
                    if not boe_id or not titulo:
                        return
                    url_xml = item.get("url_xml") or BOE_XML_URL.format(boe_id=boe_id)
                    url_html = item.get("url_html")
                    url_pdf = item.get("url_pdf")
                    if isinstance(url_pdf, dict):
                        url_pdf_str = url_pdf.get("texto")
                    else:
                        url_pdf_str = url_pdf
                    source_url = url_html or url_xml or url_pdf_str or f"https://www.boe.es/diario_boe/txt.php?id={boe_id}"

                    events.append(
                        {
                            "event_id": f"boe:{boe_id}",
                            "boe_id": boe_id,
                            "gazette": "BOE",
                            "section": sec_code,
                            "published_at": default_pub_date,
                            "title": titulo,
                            "department_name": dept_name,
                            "epigrafe": epig_name,
                            "event_type": _classify_boe_event(sec_code, titulo, epig_name),
                            "url_xml": url_xml,
                            "source_url": source_url,
                        }
                    )

                for item in _as_list(dept.get("item")):
                    if isinstance(item, dict):
                        _emit_item(item, None)
                for epig in _as_list(dept.get("epigrafe")):
                    if not isinstance(epig, dict):
                        continue
                    epig_name = (epig.get("nombre") or "").strip() or None
                    for item in _as_list(epig.get("item")):
                        if isinstance(item, dict):
                            _emit_item(item, epig_name)

    return events


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


_PERSON_HONORIFIC_RE = re.compile(
    r"(?:se\s+(?:nombra|designa|dispone\s+el\s+cese\s+de|cesa)|"
    r"vengo\s+en\s+(?:nombrar|disponer\s+el\s+cese\s+de)|"
    r"nombramiento\s+de|adjudicar\s+a)"
    r"(?P<role>[^.;:\n]{0,180}?)\s+"
    r"(?:a\s+)?(?:don|doña|d\.|dña\.)\s+"
    r"(?P<name>[A-ZÁÉÍÓÚÜÑ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ'\-]+(?:\s+[A-ZÁÉÍÓÚÜÑa-záéíóúüñ'\-]+){1,5})",
    re.IGNORECASE,
)


def parse_boe_document_xml(xml_bytes: bytes | str) -> dict[str, Any]:
    """
    Parse a BOE document XML (`xml.php?id=BOE-A-...`) extracting metadata,
    clean summary text, locality hints, and Section II.A appointee rows.
    """
    text = xml_bytes.decode("utf-8", errors="replace") if isinstance(xml_bytes, bytes) else xml_bytes
    if text.lstrip()[:200].lower().startswith(("<!doctype html", "<html")):
        raise ValueError("BOE XML endpoint returned HTML instead of XML")
    root = ET.fromstring(text)

    meta = root.find("metadatos")
    boe_id = _clean_text(meta.findtext("identificador") if meta is not None else None)
    departamento = _clean_text(meta.findtext("departamento") if meta is not None else None)
    titulo = _clean_text(meta.findtext("titulo") if meta is not None else None)
    origen = _clean_text(meta.findtext("origen_legislativo") if meta is not None else None)
    fecha_pub = _clean_text(meta.findtext("fecha_publicacion") if meta is not None else None)
    seccion = _clean_text(meta.findtext("seccion") if meta is not None else None)
    subseccion = _clean_text(meta.findtext("subseccion") if meta is not None else None)

    published_at = None
    if re.fullmatch(r"\d{8}", fecha_pub):
        published_at = f"{fecha_pub[:4]}-{fecha_pub[4:6]}-{fecha_pub[6:8]}"

    texto_el = root.find("texto")
    paragraphs: list[str] = []
    appointees: list[dict[str, Any]] = []
    localities: list[str] = []

    if texto_el is not None:
        for p in texto_el.findall(".//p"):
            ptxt = _clean_text("".join(p.itertext()))
            if ptxt:
                paragraphs.append(ptxt)
                for m in _PERSON_HONORIFIC_RE.finditer(ptxt):
                    name_cand = _clean_text(m.group("name")).rstrip(".,;:")
                    role_cand = _clean_text(m.group("role"))
                    if len(name_cand.split()) >= 2:
                        is_cese = any(w in normalize_name(ptxt[:m.end()]) for w in ("CESE", "CESA", "DISPONER EL CESE"))
                        appointees.append(
                            {
                                "full_name": name_cand,
                                "role_title": role_cand or titulo or "Alto Cargo / Funcionario",
                                "localidad": None,
                                "is_active": 0 if is_cese else 1,
                            }
                        )

        # Parse structured Annex tables (common in BOE II.A libre designación resolutions)
        for tbl in texto_el.findall(".//table"):
            headers: list[str] = []
            for th in tbl.findall(".//thead//tr[last()]//th"):
                headers.append(normalize_name("".join(th.itertext())))
            if not headers:
                first_tr = tbl.find(".//tr")
                if first_tr is not None:
                    headers = [normalize_name("".join(c.itertext())) for c in first_tr.findall("./*")]
            name_idx = next((i for i, h in enumerate(headers) if "APELLIDOS Y NOMBRE" in h or h == "NOMBRE"), None)
            role_idx = next((i for i, h in enumerate(headers) if "DENOMINACION" in h or "PUESTO" in h), None)
            loc_idx = next((i for i, h in enumerate(headers) if "LOCALIDAD" in h or "PROVINCIA" in h), None)

            if name_idx is None:
                continue
            current_section_role = ""
            for tr in tbl.findall(".//tbody/tr"):
                cells = [_clean_text("".join(td.itertext())) for td in tr.findall("./*")]
                if not cells:
                    continue
                if len(cells) <= name_idx:
                    continue
                person_raw = cells[name_idx]
                role_raw = cells[role_idx] if role_idx is not None and role_idx < len(cells) else ""
                loc_raw = cells[loc_idx] if loc_idx is not None and loc_idx < len(cells) else ""
                if not person_raw and role_raw:
                    current_section_role = role_raw
                    continue
                if not person_raw or normalize_name(person_raw) in ("DESIERTO", "DESIERTA", "VACANTE"):
                    continue
                if loc_raw:
                    localities.append(loc_raw)
                role_title = role_raw or current_section_role or titulo or "Puesto adjudicado"
                appointees.append(
                    {
                        "full_name": person_raw,
                        "role_title": role_title,
                        "localidad": loc_raw or None,
                        "is_active": 1,
                    }
                )

    summary_text = "\n".join(paragraphs)[:8000] if paragraphs else titulo
    return {
        "boe_id": boe_id,
        "departamento": departamento or None,
        "titulo": titulo,
        "origen": origen or None,
        "published_at": published_at,
        "section": f"{seccion}{subseccion}".strip() or None,
        "summary_text": summary_text,
        "localities": localities,
        "appointees": appointees,
    }


def _resolve_or_create_organism(
    loader: InvestigationLoader,
    department_name: str | None,
    *,
    source_id: str,
    run_id: str,
) -> str | None:
    if not department_name or not department_name.strip():
        return None
    norm = normalize_name(department_name)
    if not norm:
        return None

    row = loader.con.execute(
        "SELECT id FROM public_organisms WHERE name_norm = ? LIMIT 1", (norm,)
    ).fetchone()
    if row:
        return row[0]

    alias_row = loader.con.execute(
        "SELECT entity_id FROM entity_aliases WHERE entity_kind = 'organism' AND alias_norm = ? LIMIT 1",
        (norm,),
    ).fetchone()
    if alias_row:
        return alias_row[0]

    admin_level = "age"
    if "COMUNIDAD" in norm or "GENERALITAT" in norm or "JUNTA DE" in norm or "XUNTA" in norm or "GOBIERNO DE" in norm:
        admin_level = "ccaa"
    elif "AYUNTAMIENTO" in norm or "DIPUTACION" in norm or "CABILDO" in norm:
        admin_level = "local"
    elif "UNIVERSIDAD" in norm:
        admin_level = "universidad"

    return loader.upsert_organism(
        name=department_name.strip(),
        source_id=source_id,
        ingestion_run_id=run_id,
        admin_level=admin_level,
        raw_ref=f"boe_dept:{norm[:40]}",
    )


def _resolve_boe_territory(
    loader: InvestigationLoader,
    *,
    department_name: str | None,
    title: str,
    localities: list[str] | None = None,
) -> str | None:
    for loc in localities or []:
        tid = loader.resolve_territory_id(name=loc)
        if tid:
            return tid
    for candidate in (department_name, title):
        if not candidate:
            continue
        # Extract common CCAA / city mentions after "de "
        for m in re.finditer(r"\b(?:de|del|en)\s+([A-ZÁÉÍÓÚÜÑ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ\-]+(?:\s+[A-ZÁÉÍÓÚÜÑa-záéíóúüñ\-]+){0,2})", candidate):
            tid = loader.resolve_territory_id(name=m.group(1))
            if tid:
                return tid
    return loader.resolve_territory_id(nuts_code="ES")


def _iter_dates(days: int, since: str | None, until: str | None) -> list[date]:
    end_d = datetime.strptime(until, "%Y-%m-%d").date() if until else date.today()
    if since:
        start_d = datetime.strptime(since, "%Y-%m-%d").date()
    else:
        start_d = end_d - timedelta(days=max(days - 1, 0))
    if start_d > end_d:
        start_d, end_d = end_d, start_d
    out: list[date] = []
    cur = end_d
    while cur >= start_d:
        out.append(cur)
        cur -= timedelta(days=1)
    return out


def ingest_boe_events(
    db_path: Path | str | None = None,
    *,
    days: int = 3,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
    fetch_xml: bool = True,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    Ingest live BOE Datos Abiertos Sections 2A, 3, and 5A into `boe_events`.
    """
    dates = _iter_dates(days, since, until)
    today_dir = raw_dir(PIPELINE, date.today().isoformat())

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id="boe_api",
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
            all_events: list[dict[str, Any]] = []
            for d in dates:
                ymd = d.strftime("%Y%m%d")
                sum_url = BOE_SUMARIO_URL.format(ymd=ymd)
                sum_path = today_dir / f"boe_sumario_{ymd}.json"
                try:
                    raw_bytes = fetch_and_cache(
                        sum_url,
                        sum_path,
                        accept="application/json",
                        refresh=refresh,
                    )
                    last_sha = bytes_sha256(raw_bytes)
                    parsed = parse_boe_sumario_json(raw_bytes)
                    all_events.extend(parsed)
                    fetched_dates.append(d.isoformat())
                except HttpStatusError as exc:
                    if exc.status_code == 404:
                        log.info("No BOE sumario published for %s (HTTP 404)", ymd)
                        continue
                    raise

                if limit and len(all_events) >= limit:
                    break

            subset = all_events[:limit] if limit else all_events
            with loader.con:
                for ev in subset:
                    read_count += 1
                    summary_text = None
                    localities: list[str] = []
                    dept_name = ev.get("department_name")

                    if fetch_xml and ev.get("url_xml"):
                        xml_path = today_dir / f"{ev['boe_id']}.xml"
                        try:
                            xml_bytes = fetch_and_cache(
                                ev["url_xml"],
                                xml_path,
                                accept="application/xml,text/xml",
                                refresh=refresh,
                            )
                            doc_info = parse_boe_document_xml(xml_bytes)
                            summary_text = doc_info.get("summary_text")
                            localities = doc_info.get("localities") or []
                            if not dept_name and doc_info.get("departamento"):
                                dept_name = doc_info["departamento"]
                        except HttpStatusError as exc:
                            if exc.status_code == 404:
                                log.debug("BOE XML 404 for %s", ev["boe_id"])
                            else:
                                raise

                    org_id = _resolve_or_create_organism(
                        loader,
                        dept_name,
                        source_id="boe_api",
                        run_id=run_id,
                    )
                    terr_id = _resolve_boe_territory(
                        loader,
                        department_name=dept_name,
                        title=ev["title"],
                        localities=localities,
                    )
                    loader.upsert_boe_event(
                        event_id=ev["event_id"],
                        gazette="BOE",
                        section=ev["section"],
                        published_at=ev["published_at"],
                        boe_id=ev["boe_id"],
                        title=ev["title"],
                        department_name=dept_name,
                        organism_id=org_id,
                        territory_id=terr_id,
                        event_type=ev["event_type"],
                        summary_text=summary_text,
                        source_url=ev["source_url"],
                        source_id="boe_api",
                        ingestion_run_id=run_id,
                    )
                    upserted += 1

            loader.finish_run(
                run_id,
                records_read=read_count,
                records_upserted=upserted,
                records_skipped=skipped,
                raw_sha256=last_sha,
                meta={"fetched_dates": fetched_dates, "total_events": len(all_events)},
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
        "source_id": "boe_api",
        "run_id": run_id,
        "dates": fetched_dates,
        "read": read_count,
        "upserted": upserted,
        "skipped": skipped,
    }
