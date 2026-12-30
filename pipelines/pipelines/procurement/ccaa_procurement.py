"""
Modular CCAA procurement registry & isolated adapters (17 CCAA + Ceuta & Melilla).

Covers:
- Direct programmatic adapters:
  - Catalunya (`09`): Socrata PSCP (`cat_pscp`: `ybgg-dgi6`) & Menores (`cat_menores`: `qjue-2pk9`)
  - Euskadi (`16`): `euskadi_proc` REST `/procurements/v1/contracts`
  - Andalucía (`01`): `andalucia_proc` CKAN (`juntadeandalucia.es/datosabiertos`)
  - Comunitat Valenciana (`10`): `valencia_proc` CKAN (`dadesobertes.gva.es`)
  - Aragón (`02`): `aragon_proc` CKAN (`opendata.aragon.es`)
  - Castilla y León (`07`): `jcyl_proc` OpenData (`datosabiertos.jcyl.es`)
  - Madrid (`13`): `madrid_proc` CKAN (`datos.comunidad.madrid`)
  - La Rioja (`17`): `larioja_proc` (`web.larioja.org/dato-abierto`)
- Statutory / aggregated coverage:
  - Navarra (`15`): `navarra_proc` (PLACSP 1044 + documented statutory gap for minor contracts under Ley Foral 2/2018 art. 102.3)
  - Remaining CCAA (`03`, `04`, `05`, `06`, `08`, `11`, `12`, `14`, `18`, `19`): PLACSP `1044`/`1143` + `licitaciones-espana` Parquet ZIP coverage.

Per-adapter `try/except` isolation guarantees one failing CCAA portal records
`ingestion_runs.status = 'failed'` and `sources.coverage_status = 'unavailable_with_reason'`
without aborting sibling CCAA runs.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from common.db_loader import InvestigationLoader
from common.normalize import normalize_dir3, normalize_name, normalize_nif, nuts_to_province
from ._http import bytes_sha256, fetch_bytes, fetch_json, file_sha256, get_raw_dir as raw_dir
from .placsp import parse_licitaciones_parquet_or_zip, persist_contract_records

log = logging.getLogger(__name__)

PIPELINE = "procurement"

# Complete territorial matrix: State + all 17 CCAA + Ceuta (18) & Melilla (19)
CCAA_COVERAGE_MATRIX: dict[str, dict[str, Any]] = {
    "01": {"name": "Andalucía", "sources": ["andalucia_proc", "placsp_1044", "placsp_1143"], "default_status": "partial_direct"},
    "02": {"name": "Aragón", "sources": ["aragon_proc", "placsp_1044", "placsp_1143"], "default_status": "partial_direct"},
    "03": {"name": "Asturias, Principado de", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "04": {"name": "Balears, Illes", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "05": {"name": "Canarias", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "06": {"name": "Cantabria", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "07": {"name": "Castilla y León", "sources": ["jcyl_proc", "placsp_1044", "placsp_1143"], "default_status": "partial_direct"},
    "08": {"name": "Castilla-La Mancha", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "09": {"name": "Cataluña", "sources": ["cat_pscp", "cat_menores", "placsp_1044"], "default_status": "full_direct"},
    "10": {"name": "Comunitat Valenciana", "sources": ["valencia_proc", "placsp_1044", "placsp_1143"], "default_status": "partial_direct"},
    "11": {"name": "Extremadura", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "12": {"name": "Galicia", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "13": {"name": "Madrid, Comunidad de", "sources": ["madrid_proc", "placsp_1044", "placsp_1143"], "default_status": "partial_direct"},
    "14": {"name": "Murcia, Región de", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "15": {
        "name": "Navarra, Comunidad Foral de",
        "sources": ["navarra_proc", "placsp_1044"],
        "default_status": "placsp_aggregated",
        "statutory_gap": "Ley Foral 2/2018 art. 102.3: contratos menores publicados trimestralmente en PDF agregado.",
    },
    "16": {"name": "País Vasco", "sources": ["euskadi_proc", "placsp_1044", "placsp_1143"], "default_status": "full_direct"},
    "17": {"name": "Rioja, La", "sources": ["larioja_proc", "placsp_1044", "placsp_1143"], "default_status": "partial_direct"},
    "18": {"name": "Ceuta", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
    "19": {"name": "Melilla", "sources": ["placsp_1044", "placsp_1143", "licitaciones_espana"], "default_status": "placsp_aggregated"},
}

CAT_PSCP_URL = "https://analisi.transparenciacatalunya.cat/resource/ybgg-dgi6.json"
CAT_MENORES_URL = "https://analisi.transparenciacatalunya.cat/resource/qjue-2pk9.json"
EUSKADI_PROC_URL = "https://api.euskadi.eus/procurements/v1/contracts"


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace("€", "").replace(" ", "")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _date_only(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    m_es = re.match(r"(\d{2})/(\d{2})/(\d{4})", s)
    if m_es:
        return f"{m_es.group(3)}-{m_es.group(2)}-{m_es.group(1)}"
    return None


def _map_cat_contract_type(val: str | None) -> str | None:
    if not val:
        return None
    n = normalize_name(val)
    if "OBR" in n:
        return "obras"
    if "SERV" in n:
        return "servicios"
    if "SUBMIN" in n or "SUMIN" in n:
        return "suministros"
    if "CONC" in n:
        return "concesion"
    if "PRIV" in n:
        return "privado"
    return val.strip().lower()


def _map_cat_procedure(val: str | None) -> str | None:
    if not val:
        return None
    n = normalize_name(val)
    if "MENOR" in n:
        return "menor"
    if "ABIERTO" in n or "OBERT" in n:
        return "abierto"
    if "NEGOCI" in n:
        return "negociado"
    if "EMERG" in n:
        return "emergencia"
    if "MARC" in n:
        return "marco"
    return val.strip().lower()


def parse_cat_pscp_rows(
    rows: list[dict[str, Any]],
    *,
    since: str | None = None,
    until: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize Socrata Catalunya PSCP (`ybgg-dgi6`) rows into contract records."""
    if not isinstance(rows, list):
        raise ValueError("Expected JSON array from Catalunya PSCP Socrata endpoint")

    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        ext_id = str(row.get("id_intern") or row.get("codi_expedient") or f"pscp_{idx}").strip()
        expediente = (row.get("codi_expedient") or "").strip() or None
        title = (row.get("denominacio") or row.get("objecte_contracte") or f"Expediente {ext_id}").strip()
        org_name = (row.get("nom_organ") or "Generalitat / Ens Local de Catalunya").strip()
        org_dir3 = normalize_dir3(row.get("codi_dir3"))
        ine10 = (row.get("codi_ine10") or "").strip()
        mun_code = ine10[:5] if len(ine10) >= 5 and ine10[:5].isdigit() else None
        nuts = (row.get("codi_nuts") or "").strip().upper() or None
        prov = (mun_code[:2] if mun_code else None) or nuts_to_province(nuts) or "08"

        published_at = _date_only(row.get("data_publicacio_contracte"))
        awarded_at = _date_only(row.get("data_adjudicacio_contracte"))
        ref_date = awarded_at or published_at
        if since and ref_date and ref_date < since:
            continue
        if until and ref_date and ref_date > until:
            continue

        proc = _map_cat_procedure(row.get("procediment"))
        is_minor = 1 if proc == "menor" else 0
        is_emerg = 1 if proc == "emergencia" else 0

        link_obj = row.get("enllac_publicacio")
        source_url = link_obj.get("url") if isinstance(link_obj, dict) else (link_obj if isinstance(link_obj, str) else None)
        if not source_url:
            if expediente:
                source_url = f"{CAT_PSCP_URL}?codi_expedient={quote(expediente, safe='')}"
            else:
                source_url = f"{CAT_PSCP_URL}?id_intern={quote(ext_id, safe='')}"
        json_agg_obj = row.get("url_json_agregada")
        agg_url = json_agg_obj.get("url") if isinstance(json_agg_obj, dict) else None

        docs: list[dict[str, Any]] = []
        if source_url:
            docs.append(
                {
                    "doc_type": "ANUNCIO",
                    "title": f"Publicació PSCP ({row.get('fase_publicacio') or 'Detall'})",
                    "document_url": source_url,
                    "mime_type": "text/html",
                    "published_at": published_at,
                }
            )
        if agg_url:
            docs.append(
                {
                    "doc_type": "ACTA_ADJ",
                    "title": "Documents agregats PSCP",
                    "document_url": agg_url,
                    "mime_type": "application/json",
                    "published_at": awarded_at or published_at,
                }
            )

        ambit = normalize_name(row.get("nom_ambit") or "")
        scope = "local" if "LOCAL" in ambit or (org_dir3 and org_dir3.startswith("L")) else "ccaa"

        records.append(
            {
                "external_id": ext_id,
                "expediente": expediente,
                "source_scope": scope,
                "ccaa_code": "09",
                "province_code": prov,
                "nuts_code": nuts or "ES51",
                "title": title,
                "contract_type": _map_cat_contract_type(row.get("tipus_contracte")),
                "procedure_type": proc,
                "status_code": (row.get("fase_publicacio") or "").strip() or None,
                "cpv_code": (row.get("codi_cpv") or "").strip() or None,
                "estimated_value": _to_float(row.get("valor_estimat_contracte")),
                "budget_no_vat": _to_float(row.get("pressupost_licitacio_sense")),
                "budget_with_vat": _to_float(row.get("pressupost_licitacio_amb")),
                "award_amount": _to_float(row.get("import_adjudicacio_sense")),
                "award_amount_with_vat": _to_float(row.get("import_adjudicacio_amb_iva")),
                "num_offers": None,
                "is_minor_contract": is_minor,
                "is_emergency": is_emerg,
                "published_at": published_at,
                "awarded_at": awarded_at,
                "updated_at": published_at,
                "source_url": source_url,
                "organism": {
                    "dir3_code": org_dir3,
                    "nif": None,
                    "name": org_name,
                    "parent_dir3": None,
                    "admin_level": "local" if scope == "local" else "ccaa",
                    "ccaa_code": "09",
                    "province_code": prov,
                    "municipality_code": mun_code,
                },
                "winner": {
                    "name": (row.get("denominacio_adjudicatari") or "").strip() or None,
                    "nif": (row.get("identificacio_adjudicatari") or "").strip() or None,
                    "nuts_code": None,
                    "is_sme": None,
                },
                "documents": docs,
            }
        )
    return records


def parse_cat_menores_rows(
    rows: list[dict[str, Any]],
    *,
    since: str | None = None,
    until: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize Socrata Catalunya minor contracts (`qjue-2pk9`) rows."""
    if not isinstance(rows, list):
        raise ValueError("Expected JSON array from Catalunya minor contracts Socrata endpoint")

    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        any_str = str(row.get("any") or "").strip()
        exp = str(row.get("codi_d_expedient") or f"menor_{any_str}_{idx}").strip()
        ext_id = f"{any_str}:{exp}" if any_str else exp
        pub_date = f"{any_str}-01-01" if len(any_str) == 4 and any_str.isdigit() else None
        if since and pub_date and pub_date < since:
            continue
        if until and pub_date and pub_date > until:
            continue

        org_name = (
            row.get("rgan_de_contractaci")
            or row.get("departament_d_adscripci")
            or "Generalitat de Catalunya"
        ).strip()
        title = (row.get("objecte_del_contracte") or f"Contracte menor {exp}").strip()

        raw_exp = str(row.get("codi_d_expedient") or "").strip()
        raw_nif = str(row.get("nif_adjudicatari") or "").strip()
        if raw_exp:
            menores_source_url = f"{CAT_MENORES_URL}?codi_d_expedient={quote(raw_exp, safe='')}"
        elif raw_nif:
            menores_source_url = f"{CAT_MENORES_URL}?nif_adjudicatari={quote(raw_nif, safe='')}"
        elif any_str:
            menores_source_url = f"{CAT_MENORES_URL}?any={quote(any_str, safe='')}"
        else:
            menores_source_url = CAT_MENORES_URL

        records.append(
            {
                "external_id": ext_id,
                "expediente": exp,
                "source_scope": "ccaa",
                "ccaa_code": "09",
                "province_code": "08",
                "nuts_code": "ES51",
                "title": title,
                "contract_type": _map_cat_contract_type(row.get("tipus_de_contracte")),
                "procedure_type": "menor",
                "status_code": "ADJ",
                "cpv_code": None,
                "estimated_value": _to_float(row.get("import_adjudicat_sense_iva")),
                "budget_no_vat": _to_float(row.get("import_adjudicat_sense_iva")),
                "budget_with_vat": None,
                "award_amount": _to_float(row.get("import_adjudicat_sense_iva")),
                "award_amount_with_vat": None,
                "num_offers": 1,
                "is_minor_contract": 1,
                "is_emergency": 0,
                "published_at": pub_date,
                "awarded_at": pub_date,
                "updated_at": pub_date,
                "source_url": menores_source_url,
                "organism": {
                    "dir3_code": None,
                    "nif": None,
                    "name": org_name,
                    "parent_dir3": None,
                    "admin_level": "ccaa",
                    "ccaa_code": "09",
                    "province_code": "08",
                },
                "winner": {
                    "name": (row.get("empresa_adjudicat_ria") or "").strip() or None,
                    "nif": (row.get("nif_adjudicatari") or "").strip() or None,
                    "nuts_code": None,
                    "is_sme": None,
                },
                "documents": [],
            }
        )
    return records


def _parse_generic_ckan_csv_or_json(
    data: bytes,
    *,
    ccaa_code: str,
    source_url: str,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Parse heterogeneous CCAA CSV/JSON procurement exports into Agora contract records."""
    text = data.decode("utf-8-sig", errors="replace")
    stripped = text.lstrip()
    rows: list[dict[str, Any]] = []
    if stripped.startswith(("[", "{")):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            for key in ("items", "results", "records", "content", "data", "contracts"):
                if isinstance(parsed.get(key), list):
                    rows = parsed[key]
                    break
        elif isinstance(parsed, list):
            rows = parsed
    else:
        sample = "\n".join(text.splitlines()[:5])
        delimiter = ";" if sample.count(";") >= sample.count(",") else ","
        rows = list(csv.DictReader(io.StringIO(text), delimiter=delimiter))

    if not rows:
        raise ValueError(f"Zero procurement rows parsed from {source_url}")

    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        norm_row = {normalize_name(str(k)): v for k, v in row.items() if k is not None}

        def _g(*candidates: str) -> Any:
            for c in candidates:
                nc = normalize_name(c)
                if nc in norm_row and norm_row[nc] not in (None, ""):
                    return norm_row[nc]
            return None

        ext_id = str(_g("ID", "ID_CONTRATO", "EXPEDIENTE", "CODIGO_EXPEDIENTE", "NUM_EXPEDIENTE", "CODIGO") or f"{ccaa_code}_{idx}").strip()
        exp = str(_g("EXPEDIENTE", "CODIGO_EXPEDIENTE", "NUM_EXPEDIENTE") or ext_id).strip()
        title = str(_g("OBJETO", "OBJETO_CONTRATO", "TITULO", "DESCRIPCION", "DENOMINACION") or f"Contrato {ext_id}").strip()
        org_name = str(_g("ORGANO_CONTRATACION", "ORGANO", "ENTIDAD", "CONSEJERIA", "ORGANISMO") or f"Administración CCAA {ccaa_code}").strip()
        org_dir3 = normalize_dir3(str(_g("DIR3", "CODI_DIR3", "CODIGO_DIR3") or ""))
        winner_name = _g("ADJUDICATARIO", "EMPRESA", "CONTRATISTA", "RAZON_SOCIAL", "TERCERO")
        winner_nif = _g("NIF_ADJUDICATARIO", "CIF_ADJUDICATARIO", "NIF", "CIF")
        award_amt = _to_float(_g("IMPORTE_ADJUDICACION", "IMPORTE", "IMPORTE_SIN_IVA", "IMPORTE_CON_IVA"))
        award_date = _date_only(_g("FECHA_ADJUDICACION", "FECHA_FORMALIZACION", "FECHA"))
        pub_date = _date_only(_g("FECHA_PUBLICACION", "FECHA_CONTRATO")) or award_date
        ref_date = award_date or pub_date
        if since and ref_date and ref_date < since:
            continue
        if until and ref_date and ref_date > until:
            continue

        proc_str = str(_g("PROCEDIMIENTO", "TIPO_PROCEDIMIENTO") or "")
        is_minor = 1 if "MENOR" in normalize_name(proc_str) else 0
        records.append(
            {
                "external_id": ext_id,
                "expediente": exp,
                "source_scope": "ccaa",
                "ccaa_code": ccaa_code,
                "province_code": None,
                "nuts_code": None,
                "title": title,
                "contract_type": _map_cat_contract_type(str(_g("TIPO_CONTRATO", "TIPO") or "") or None),
                "procedure_type": _map_cat_procedure(proc_str or None) or ("menor" if is_minor else None),
                "status_code": str(_g("ESTADO") or "ADJ").strip(),
                "cpv_code": str(_g("CPV", "CODIGO_CPV") or "").strip() or None,
                "estimated_value": _to_float(_g("VALOR_ESTIMADO")),
                "budget_no_vat": _to_float(_g("PRESUPUESTO_SIN_IVA", "PRESUPUESTO_LICITACION")),
                "budget_with_vat": _to_float(_g("PRESUPUESTO_CON_IVA")),
                "award_amount": award_amt,
                "award_amount_with_vat": None,
                "num_offers": None,
                "is_minor_contract": is_minor,
                "is_emergency": 1 if "EMERG" in normalize_name(proc_str) else 0,
                "published_at": pub_date,
                "awarded_at": award_date,
                "updated_at": award_date or pub_date,
                "source_url": str(_g("URL", "ENLACE") or source_url),
                "organism": {
                    "dir3_code": org_dir3,
                    "nif": None,
                    "name": org_name,
                    "parent_dir3": None,
                    "admin_level": "ccaa",
                    "ccaa_code": ccaa_code,
                    "province_code": None,
                },
                "winner": {
                    "name": str(winner_name).strip() if winner_name else None,
                    "nif": str(winner_nif).strip() if winner_nif else None,
                    "nuts_code": None,
                    "is_sme": None,
                },
                "documents": [],
            }
        )
        if limit is not None and len(records) >= limit:
            break
    return records


def _discover_and_fetch_ckan_resource(
    search_url: str,
    *,
    query: str,
    ccaa_code: str,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], bytes, str]:
    """Query CKAN `package_search`, pick best CSV/JSON resource, fetch and parse strictly."""
    payload, raw_meta = fetch_json(search_url, params={"q": query, "rows": 5})
    results = (payload.get("result") or {}).get("results") or []
    resource_url: str | None = None
    for pkg in results:
        for res in pkg.get("resources") or []:
            fmt = (res.get("format") or "").strip().upper()
            url = (res.get("url") or "").strip()
            if url and fmt in ("JSON", "CSV", "TSV", "TXT"):
                resource_url = url
                break
        if resource_url:
            break
    if not resource_url:
        raise ValueError(f"No downloadable CSV/JSON procurement resource found via CKAN {search_url}")
    raw_bytes, _ = fetch_bytes(resource_url, expect_non_html=True)
    records = _parse_generic_ckan_csv_or_json(
        raw_bytes,
        ccaa_code=ccaa_code,
        source_url=resource_url,
        since=since,
        until=until,
        limit=limit,
    )
    return records, raw_bytes, resource_url


def _ingest_cat_pscp(
    loader: InvestigationLoader,
    *,
    limit: int | None,
    since: str | None,
    until: str | None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    source_id = "cat_pscp"
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / "cat_pscp.json")
    run_id = loader.start_run(source_id=source_id, pipeline_name=f"procurement:{source_id}", raw_path=raw_path)
    try:
        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
            rows = json.loads(raw_bytes.decode("utf-8-sig"))
        else:
            params: dict[str, Any] = {"$limit": limit or 100, "$order": "data_publicacio_contracte DESC"}
            if since:
                params["$where"] = f"data_publicacio_contracte >= '{since}T00:00:00'"
            rows, raw_bytes = fetch_json(CAT_PSCP_URL, params=params)
            partial = raw_path.with_suffix(".json.part")
            partial.write_bytes(raw_bytes)
            partial.replace(raw_path)

        digest = bytes_sha256(raw_bytes)
        records = parse_cat_pscp_rows(rows, since=since, until=until)
        if limit is not None:
            records = records[:limit]
        read_n, upserted_n, skipped_n = persist_contract_records(
            loader, records, source_id=source_id, run_id=run_id, raw_sha256=digest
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
        return {"source_id": source_id, "ccaa_code": "09", "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
    except Exception as exc:
        loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
        raise


def _ingest_cat_menores(
    loader: InvestigationLoader,
    *,
    limit: int | None,
    since: str | None,
    until: str | None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    source_id = "cat_menores"
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / "cat_menores.json")
    run_id = loader.start_run(source_id=source_id, pipeline_name=f"procurement:{source_id}", raw_path=raw_path)
    try:
        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
            rows = json.loads(raw_bytes.decode("utf-8-sig"))
        else:
            params: dict[str, Any] = {"$limit": limit or 100, "$order": "any DESC"}
            rows, raw_bytes = fetch_json(CAT_MENORES_URL, params=params)
            partial = raw_path.with_suffix(".json.part")
            partial.write_bytes(raw_bytes)
            partial.replace(raw_path)

        digest = bytes_sha256(raw_bytes)
        records = parse_cat_menores_rows(rows, since=since, until=until)
        if limit is not None:
            records = records[:limit]
        read_n, upserted_n, skipped_n = persist_contract_records(
            loader, records, source_id=source_id, run_id=run_id, raw_sha256=digest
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
        return {"source_id": source_id, "ccaa_code": "09", "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
    except Exception as exc:
        loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
        raise


def _ingest_euskadi_proc(
    loader: InvestigationLoader,
    *,
    limit: int | None,
    since: str | None,
    until: str | None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    source_id = "euskadi_proc"
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / "euskadi_proc.json")
    run_id = loader.start_run(source_id=source_id, pipeline_name=f"procurement:{source_id}", raw_path=raw_path)
    try:
        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
        else:
            _, raw_bytes = fetch_json(
                EUSKADI_PROC_URL,
                params={"_elements": min(limit or 50, 100), "_page": 1},
            )
            partial = raw_path.with_suffix(".json.part")
            partial.write_bytes(raw_bytes)
            partial.replace(raw_path)
        digest = bytes_sha256(raw_bytes)
        records = _parse_generic_ckan_csv_or_json(
            raw_bytes, ccaa_code="16", source_url=EUSKADI_PROC_URL, since=since, until=until, limit=limit
        )
        read_n, upserted_n, skipped_n = persist_contract_records(
            loader, records, source_id=source_id, run_id=run_id, raw_sha256=digest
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
        return {"source_id": source_id, "ccaa_code": "16", "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
    except Exception as exc:
        loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
        raise


def _make_ckan_adapter(source_id: str, ccaa_code: str, search_url: str, query: str) -> Callable[..., dict[str, Any]]:
    def _adapter(
        loader: InvestigationLoader,
        *,
        limit: int | None,
        since: str | None,
        until: str | None,
        from_local: Path | None = None,
    ) -> dict[str, Any]:
        retrieved = date.today().isoformat()
        rdir = raw_dir(PIPELINE, retrieved)
        raw_path = Path(from_local) if from_local else (rdir / f"{source_id}.dat")
        run_id = loader.start_run(source_id=source_id, pipeline_name=f"procurement:{source_id}", raw_path=raw_path)
        try:
            if from_local is not None:
                raw_bytes = raw_path.read_bytes()
                records = _parse_generic_ckan_csv_or_json(
                    raw_bytes, ccaa_code=ccaa_code, source_url=str(raw_path), since=since, until=until, limit=limit
                )
            else:
                records, raw_bytes, res_url = _discover_and_fetch_ckan_resource(
                    search_url, query=query, ccaa_code=ccaa_code, since=since, until=until, limit=limit
                )
                partial = raw_path.with_suffix(".dat.part")
                partial.write_bytes(raw_bytes)
                partial.replace(raw_path)
            digest = bytes_sha256(raw_bytes)
            read_n, upserted_n, skipped_n = persist_contract_records(
                loader, records, source_id=source_id, run_id=run_id, raw_sha256=digest
            )
            loader.finish_run(
                run_id,
                records_read=read_n,
                records_upserted=upserted_n,
                records_skipped=skipped_n,
                raw_path=raw_path,
                raw_sha256=digest,
                coverage_status="partial_direct",
            )
            return {"source_id": source_id, "ccaa_code": ccaa_code, "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
        except Exception as exc:
            loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
            raise

    return _adapter


def _ingest_larioja_proc(
    loader: InvestigationLoader,
    *,
    limit: int | None,
    since: str | None,
    until: str | None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    source_id = "larioja_proc"
    url = "https://web.larioja.org/dato-abierto"
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / "larioja_proc.csv")
    run_id = loader.start_run(source_id=source_id, pipeline_name=f"procurement:{source_id}", raw_path=raw_path)
    try:
        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
        else:
            raw_bytes, _ = fetch_bytes(url, expect_non_html=True)
            partial = raw_path.with_suffix(".csv.part")
            partial.write_bytes(raw_bytes)
            partial.replace(raw_path)
        digest = bytes_sha256(raw_bytes)
        records = _parse_generic_ckan_csv_or_json(
            raw_bytes, ccaa_code="17", source_url=url, since=since, until=until, limit=limit
        )
        read_n, upserted_n, skipped_n = persist_contract_records(
            loader, records, source_id=source_id, run_id=run_id, raw_sha256=digest
        )
        loader.finish_run(
            run_id,
            records_read=read_n,
            records_upserted=upserted_n,
            records_skipped=skipped_n,
            raw_path=raw_path,
            raw_sha256=digest,
            coverage_status="partial_direct",
        )
        return {"source_id": source_id, "ccaa_code": "17", "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
    except Exception as exc:
        loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
        raise


def _ingest_jcyl_proc(
    loader: InvestigationLoader,
    *,
    limit: int | None,
    since: str | None,
    until: str | None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    source_id = "jcyl_proc"
    url = "https://analisis.datosabiertos.jcyl.es/api/explore/v2.1/catalog/datasets/registro-de-contratos/exports/json"
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / "jcyl_proc.json")
    run_id = loader.start_run(source_id=source_id, pipeline_name=f"procurement:{source_id}", raw_path=raw_path)
    try:
        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
        else:
            raw_bytes, _ = fetch_bytes(url, params={"limit": limit or 100}, expect_non_html=True)
            partial = raw_path.with_suffix(".json.part")
            partial.write_bytes(raw_bytes)
            partial.replace(raw_path)
        digest = bytes_sha256(raw_bytes)
        records = _parse_generic_ckan_csv_or_json(
            raw_bytes, ccaa_code="07", source_url=url, since=since, until=until, limit=limit
        )
        read_n, upserted_n, skipped_n = persist_contract_records(
            loader, records, source_id=source_id, run_id=run_id, raw_sha256=digest
        )
        loader.finish_run(
            run_id,
            records_read=read_n,
            records_upserted=upserted_n,
            records_skipped=skipped_n,
            raw_path=raw_path,
            raw_sha256=digest,
            coverage_status="partial_direct",
        )
        return {"source_id": source_id, "ccaa_code": "07", "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
    except Exception as exc:
        loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
        raise


def _record_navarra_statutory_gap(
    loader: InvestigationLoader,
    *,
    limit: int | None = None,
    since: str | None = None,
    until: str | None = None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    """
    Document Navarra's statutory minor-contract publication gap while allowing local Parquet replay.
    """
    source_id = "navarra_proc"
    if from_local is not None:
        raw_path = Path(from_local)
        digest = file_sha256(raw_path)
        run_id = loader.start_run(source_id=source_id, pipeline_name=f"procurement:{source_id}", raw_path=raw_path, raw_sha256=digest)
        try:
            records = parse_licitaciones_parquet_or_zip(raw_path, default_scope="ccaa", since=since, until=until, limit=limit)
            for r in records:
                r["ccaa_code"] = "15"
            read_n, upserted_n, skipped_n = persist_contract_records(loader, records, source_id=source_id, run_id=run_id, raw_sha256=digest)
            loader.finish_run(run_id, records_read=read_n, records_upserted=upserted_n, records_skipped=skipped_n, coverage_status="partial_direct")
            return {"source_id": source_id, "ccaa_code": "15", "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
        except Exception as exc:
            loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
            raise

    with loader.con:
        loader.con.execute(
            "UPDATE sources SET coverage_status = 'placsp_aggregated' WHERE id = 'navarra_proc'"
        )
    return {
        "source_id": source_id,
        "ccaa_code": "15",
        "status": "documented_gap",
        "coverage_status": "placsp_aggregated",
        "notes": CCAA_COVERAGE_MATRIX["15"]["statutory_gap"],
    }


CCAA_ADAPTERS: dict[str, dict[str, Any]] = {
    "cat_pscp": {"ccaa_code": "09", "fn": _ingest_cat_pscp},
    "cat_menores": {"ccaa_code": "09", "fn": _ingest_cat_menores},
    "euskadi_proc": {"ccaa_code": "16", "fn": _ingest_euskadi_proc},
    "andalucia_proc": {
        "ccaa_code": "01",
        "fn": _make_ckan_adapter(
            "andalucia_proc",
            "01",
            "https://www.juntadeandalucia.es/datosabiertos/portal/api/3/action/package_search",
            "contratos menores",
        ),
    },
    "valencia_proc": {
        "ccaa_code": "10",
        "fn": _make_ckan_adapter(
            "valencia_proc",
            "10",
            "https://dadesobertes.gva.es/api/3/action/package_search",
            "contractes",
        ),
    },
    "aragon_proc": {
        "ccaa_code": "02",
        "fn": _make_ckan_adapter(
            "aragon_proc",
            "02",
            "https://opendata.aragon.es/api/3/action/package_search",
            "contratos",
        ),
    },
    "jcyl_proc": {"ccaa_code": "07", "fn": _ingest_jcyl_proc},
    "madrid_proc": {
        "ccaa_code": "13",
        "fn": _make_ckan_adapter(
            "madrid_proc",
            "13",
            "https://datos.comunidad.madrid/catalogo/api/3/action/package_search",
            "contratos",
        ),
    },
    "larioja_proc": {"ccaa_code": "17", "fn": _ingest_larioja_proc},
    "navarra_proc": {"ccaa_code": "15", "fn": _record_navarra_statutory_gap},
}


def run_ccaa_procurement(
    loader: InvestigationLoader,
    *,
    source: str = "all",
    ccaa: str | None = None,
    limit: int | None = 100,
    since: str | None = None,
    until: str | None = None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    """
    Execute CCAA procurement adapters with strict per-CCAA `try/except` isolation.
    A failure in one CCAA portal updates its `coverage_status` and `ingestion_runs`
    without aborting sibling CCAA runs.
    """
    ccaa_norm = ccaa.strip().zfill(2) if ccaa else None
    selected_adapters: list[str] = []

    if source in CCAA_ADAPTERS:
        selected_adapters = [source]
    elif source == "all":
        for src_id, spec in CCAA_ADAPTERS.items():
            if ccaa_norm and spec["ccaa_code"] != ccaa_norm:
                continue
            selected_adapters.append(src_id)
    else:
        return {"runs": [], "errors": [], "coverage_matrix": CCAA_COVERAGE_MATRIX}

    runs: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for src_id in selected_adapters:
        spec = CCAA_ADAPTERS[src_id]
        try:
            res = spec["fn"](
                loader,
                limit=limit,
                since=since,
                until=until,
                from_local=from_local if source == src_id else None,
            )
            runs.append(res)
        except Exception as exc:
            log.warning("CCAA procurement adapter %s (%s) failed cleanly: %s", src_id, spec["ccaa_code"], exc)
            errors.append(
                {
                    "source_id": src_id,
                    "ccaa_code": spec["ccaa_code"],
                    "error": str(exc),
                }
            )

    return {
        "runs": runs,
        "errors": errors,
        "ccaa_filtered": ccaa_norm,
        "coverage_matrix": CCAA_COVERAGE_MATRIX,
    }
