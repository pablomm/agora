"""
CCAA subsidies adapters (Catalunya RAISC, Andalucía, Valencia, Euskadi + BDNS AUTONOMICA).

Starts with Catalunya RAISC (`cat_raisc`, `s9xt-n979` via Socrata), preserving the
`codi_bdns` cross-key so `Benef. no publicable` rows can be flagged (`is_masked_beneficiary=1`)
and matched against BDNS concessions. Includes per-CCAA `try/except` isolation.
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

from common.db_loader import InvestigationLoader
from common.normalize import is_masked_nif, normalize_name, normalize_nif
from pipelines.procurement._http import bytes_sha256, fetch_bytes, fetch_json, get_raw_dir as raw_dir

from .bdns import persist_subsidy_records

log = logging.getLogger(__name__)

PIPELINE = "subsidies"

CAT_RAISC_URL = "https://analisi.transparenciacatalunya.cat/resource/s9xt-n979.json"

_PERSON_NIF_RE = re.compile(r"^(?:\d{8}[A-Z]|[XYZ]\d{7}[A-Z])$")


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


def parse_cat_raisc_rows(
    rows: list[dict[str, Any]],
    *,
    since: str | None = None,
    until: str | None = None,
) -> list[dict[str, Any]]:
    """
    Normalize Catalunya RAISC (`s9xt-n979`) Socrata rows, preserving `codi_bdns`
    and flagging `Benef. no publicable` rows as `is_masked_beneficiary = 1`.
    """
    if not isinstance(rows, list):
        raise ValueError("Expected JSON array from Catalunya RAISC Socrata endpoint")

    records: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        clau = str(row.get("clau") or "").strip()
        codi_raisc = str(row.get("codi_raisc") or "").strip()
        disc = str(row.get("discriminador_de_la_concessi") or "").strip()
        cod_concesion = clau or (f"{codi_raisc}:{disc}" if codi_raisc else f"raisc_{idx}")
        codi_bdns = str(row.get("codi_bdns") or "").strip() or None

        granted_at = _date_only(row.get("data_concessi"))
        if since and granted_at and granted_at < since:
            continue
        if until and granted_at and granted_at > until:
            continue

        cif_raw = (row.get("cif_beneficiari") or "").strip() or None
        name_raw = (row.get("ra_social_del_beneficiari") or "").strip() or None
        non_pub = (
            is_masked_nif(cif_raw)
            or (cif_raw is not None and "NO PUBLICABLE" in normalize_name(cif_raw))
            or (name_raw is not None and "NO PUBLICABLE" in normalize_name(name_raw))
        )

        if non_pub:
            beneficiary = {
                "nif_raw": cif_raw or "Benef. no publicable",
                "nif_norm": None,
                "name": name_raw or "Benef. no publicable",
                "is_masked": 1,
                "is_person": True,
            }
        else:
            nif_norm = normalize_nif(cif_raw)
            is_person = bool(nif_norm and _PERSON_NIF_RE.match(nif_norm))
            beneficiary = {
                "nif_raw": cif_raw,
                "nif_norm": nif_norm,
                "name": name_raw or (f"Beneficiari {nif_norm}" if nif_norm else None),
                "is_masked": 0,
                "is_person": is_person,
            }

        org_name = (
            row.get("departament_o_entitat_local_d_adscripci_")
            or row.get("entitat_oo_aa_o_departament_1")
            or "Generalitat de Catalunya"
        ).strip()
        title = (
            row.get("t_tol_convocat_ria_castell")
            or row.get("t_tol_convocat_ria_catal")
            or row.get("objecte_de_la_convocat_ria")
            or f"Ajut RAISC {cod_concesion}"
        ).strip()

        codi_ter = str(row.get("codi_territorial") or "").strip()
        prov_code: str | None = None
        if "_" in codi_ter:
            parts = codi_ter.split("_")
            if len(parts) >= 2 and len(parts[1]) == 2 and parts[1].isdigit():
                prov_code = parts[1]

        admin_txt = normalize_name(row.get("administraci_") or "")
        scope = "local" if "LOCAL" in admin_txt else "ccaa"

        records.append(
            {
                "subsidy_id": f"sub:cat_raisc:{cod_concesion}",
                "bdns_convocatoria_id": codi_bdns,
                "cod_concesion": cod_concesion,
                "source_scope": scope,
                "ccaa_code": "09",
                "province_code": prov_code or "08",
                "organism_name": org_name,
                "organism_admin_level": "local" if scope == "local" else "ccaa",
                "beneficiary": beneficiary,
                "title": title,
                "instrument": (row.get("tipus_d_instument_d_ajut_1") or row.get("tipus_d_instument_d_ajut") or "").strip() or None,
                "amount": _to_float(row.get("import_subvenci_pr_stec_ajut")),
                "equivalent_aid": _to_float(row.get("import_ajuda_equivalent")),
                "granted_at": granted_at,
                "registered_at": granted_at,
                "regulatory_url": row.get("bases_reguladores_url_castell") or row.get("bases_reguladores_url_catal"),
                "source_url": f"https://analisi.transparenciacatalunya.cat/resource/s9xt-n979.json?codi_raisc={codi_raisc}" if codi_raisc else CAT_RAISC_URL,
            }
        )
    return records


def _parse_generic_subsidies_payload(
    data: bytes,
    *,
    source_id: str,
    ccaa_code: str,
    source_url: str,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    text = data.decode("utf-8-sig", errors="replace")
    stripped = text.lstrip()
    rows: list[dict[str, Any]] = []
    if stripped.startswith(("[", "{")):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            for key in ("items", "results", "records", "content", "data", "subsidies"):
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
        raise ValueError(f"Zero subsidy rows parsed from {source_url}")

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

        cod = str(_g("ID", "COD_CONCESION", "CODIGO", "EXPEDIENTE", "CLAVE") or f"{ccaa_code}_{idx}").strip()
        granted_at = _date_only(_g("FECHA_CONCESION", "FECHA", "DATA_CONCESSIO"))
        if since and granted_at and granted_at < since:
            continue
        if until and granted_at and granted_at > until:
            continue

        nif_raw = str(_g("NIF_BENEFICIARIO", "CIF_BENEFICIARIO", "NIF", "CIF") or "").strip() or None
        name_raw = str(_g("BENEFICIARIO", "RAZON_SOCIAL", "ENTIDAD_BENEFICIARIA", "NOMBRE") or "").strip() or None
        masked = is_masked_nif(nif_raw) or (name_raw is not None and "NO PUBLICABLE" in normalize_name(name_raw))
        nif_norm = None if masked else normalize_nif(nif_raw)
        is_person = masked or bool(nif_norm and _PERSON_NIF_RE.match(nif_norm))

        records.append(
            {
                "subsidy_id": f"sub:{source_id}:{cod}",
                "bdns_convocatoria_id": str(_g("COD_BDNS", "BDNS", "NUMERO_CONVOCATORIA") or "").strip() or None,
                "cod_concesion": cod,
                "source_scope": "ccaa",
                "ccaa_code": ccaa_code,
                "organism_name": str(_g("ORGANISMO", "CONSEJERIA", "ENTIDAD_CONCEDENTE", "DEPARTAMENTO") or f"Administración CCAA {ccaa_code}").strip(),
                "organism_admin_level": "ccaa",
                "beneficiary": {
                    "nif_raw": nif_raw,
                    "nif_norm": nif_norm,
                    "name": name_raw or (f"Beneficiario {nif_norm}" if nif_norm else None),
                    "is_masked": 1 if masked else 0,
                    "is_person": is_person,
                },
                "title": str(_g("CONVOCATORIA", "OBJETO", "TITULO", "DESCRIPCION") or f"Subvención {cod}").strip(),
                "instrument": str(_g("INSTRUMENTO", "TIPO_AYUDA") or "").strip() or None,
                "amount": _to_float(_g("IMPORTE", "IMPORTE_CONCEDIDO", "CUANTIA")),
                "equivalent_aid": _to_float(_g("AYUDA_EQUIVALENTE")),
                "granted_at": granted_at,
                "registered_at": granted_at,
                "regulatory_url": str(_g("URL_BASES") or "").strip() or None,
                "source_url": source_url,
            }
        )
        if limit is not None and len(records) >= limit:
            break
    return records


def _ingest_cat_raisc(
    loader: InvestigationLoader,
    *,
    limit: int | None,
    since: str | None,
    until: str | None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    source_id = "cat_raisc"
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / "cat_raisc.json")
    run_id = loader.start_run(source_id=source_id, pipeline_name=f"subsidies:{source_id}", raw_path=raw_path)
    try:
        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
            rows = json.loads(raw_bytes.decode("utf-8-sig"))
        else:
            params: dict[str, Any] = {"$limit": limit or 100, "$order": "data_concessi DESC"}
            if since:
                params["$where"] = f"data_concessi >= '{since}T00:00:00'"
            rows, raw_bytes = fetch_json(CAT_RAISC_URL, params=params)
            partial = raw_path.with_suffix(".json.part")
            partial.write_bytes(raw_bytes)
            partial.replace(raw_path)

        digest = bytes_sha256(raw_bytes)
        records = parse_cat_raisc_rows(rows, since=since, until=until)
        if limit is not None:
            records = records[:limit]
        read_n, upserted_n, skipped_n = persist_subsidy_records(
            loader, records, source_id=source_id, run_id=run_id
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


def _make_ckan_sub_adapter(source_id: str, ccaa_code: str, search_url: str, query: str) -> Callable[..., dict[str, Any]]:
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
        run_id = loader.start_run(source_id=source_id, pipeline_name=f"subsidies:{source_id}", raw_path=raw_path)
        try:
            if from_local is not None:
                raw_bytes = raw_path.read_bytes()
                res_url = str(raw_path)
            else:
                payload, _ = fetch_json(search_url, params={"q": query, "rows": 5})
                results = (payload.get("result") or {}).get("results") or []
                res_url = ""
                for pkg in results:
                    for res in pkg.get("resources") or []:
                        fmt = (res.get("format") or "").strip().upper()
                        url = (res.get("url") or "").strip()
                        if url and fmt in ("CSV", "JSON", "TSV", "TXT"):
                            res_url = url
                            break
                    if res_url:
                        break
                if not res_url:
                    raise ValueError(f"No downloadable CSV/JSON subsidy resource found via CKAN {search_url}")
                raw_bytes, _ = fetch_bytes(res_url, expect_non_html=True)
                partial = raw_path.with_suffix(".dat.part")
                partial.write_bytes(raw_bytes)
                partial.replace(raw_path)

            digest = bytes_sha256(raw_bytes)
            records = _parse_generic_subsidies_payload(
                raw_bytes,
                source_id=source_id,
                ccaa_code=ccaa_code,
                source_url=res_url,
                since=since,
                until=until,
                limit=limit,
            )
            read_n, upserted_n, skipped_n = persist_subsidy_records(
                loader, records, source_id=source_id, run_id=run_id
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


def _ingest_euskadi_sub(
    loader: InvestigationLoader,
    *,
    limit: int | None,
    since: str | None,
    until: str | None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    source_id = "euskadi_sub"
    url = "https://opendata.euskadi.eus/api/grants"
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    raw_path = Path(from_local) if from_local else (rdir / "euskadi_sub.json")
    run_id = loader.start_run(source_id=source_id, pipeline_name=f"subsidies:{source_id}", raw_path=raw_path)
    try:
        if from_local is not None:
            raw_bytes = raw_path.read_bytes()
        else:
            _, raw_bytes = fetch_json(url, params={"_elements": limit or 50})
            partial = raw_path.with_suffix(".json.part")
            partial.write_bytes(raw_bytes)
            partial.replace(raw_path)
        digest = bytes_sha256(raw_bytes)
        records = _parse_generic_subsidies_payload(
            raw_bytes,
            source_id=source_id,
            ccaa_code="16",
            source_url=url,
            since=since,
            until=until,
            limit=limit,
        )
        read_n, upserted_n, skipped_n = persist_subsidy_records(
            loader, records, source_id=source_id, run_id=run_id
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
        return {"source_id": source_id, "ccaa_code": "16", "run_id": run_id, "status": "success", "read": read_n, "upserted": upserted_n}
    except Exception as exc:
        loader.fail_run(run_id, str(exc), coverage_status="unavailable_with_reason")
        raise


CCAA_SUBSIDY_ADAPTERS: dict[str, dict[str, Any]] = {
    "cat_raisc": {"ccaa_code": "09", "fn": _ingest_cat_raisc},
    "andalucia_sub": {
        "ccaa_code": "01",
        "fn": _make_ckan_sub_adapter(
            "andalucia_sub",
            "01",
            "https://www.juntadeandalucia.es/datosabiertos/portal/api/3/action/package_search",
            "subvenciones",
        ),
    },
    "valencia_sub": {
        "ccaa_code": "10",
        "fn": _make_ckan_sub_adapter(
            "valencia_sub",
            "10",
            "https://dadesobertes.gva.es/api/3/action/package_search",
            "subvencions",
        ),
    },
    "euskadi_sub": {"ccaa_code": "16", "fn": _ingest_euskadi_sub},
}


def run_ccaa_subsidies(
    loader: InvestigationLoader,
    *,
    source: str = "all",
    ccaa: str | None = None,
    limit: int | None = 100,
    since: str | None = None,
    until: str | None = None,
    from_local: Path | None = None,
) -> dict[str, Any]:
    """Run CCAA subsidy adapters with strict per-CCAA `try/except` isolation."""
    ccaa_norm = ccaa.strip().zfill(2) if ccaa else None
    selected: list[str] = []

    if source in CCAA_SUBSIDY_ADAPTERS:
        selected = [source]
    elif source == "all":
        for src_id, spec in CCAA_SUBSIDY_ADAPTERS.items():
            if ccaa_norm and spec["ccaa_code"] != ccaa_norm:
                continue
            selected.append(src_id)
    else:
        return {"runs": [], "errors": []}

    runs: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for src_id in selected:
        spec = CCAA_SUBSIDY_ADAPTERS[src_id]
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
            log.warning("CCAA subsidy adapter %s (%s) failed cleanly: %s", src_id, spec["ccaa_code"], exc)
            errors.append(
                {
                    "source_id": src_id,
                    "ccaa_code": spec["ccaa_code"],
                    "error": str(exc),
                }
            )

    return {"runs": runs, "errors": errors}
