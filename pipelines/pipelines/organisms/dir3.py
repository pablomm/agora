"""
DIR3 / FACe / Municipal Crosswalk ingestion for `public_organisms`.

Sources:
1. Community municipal crosswalk (`BquantFinance/Administracion-fuentes-publicas`, `datos/municipios.csv`):
   8,132 Spanish municipalities linking INE code <-> DIR3 `L01...` <-> NIF <-> NUTS3 <-> coordinates.
2. FACe Live DIR3 Relations CSV (`https://proveedores.face.gob.es/api/v1/relations.csv`):
   Active Oficina Contable / Órgano Gestor / Unidad Tramitadora hierarchy.
3. Optional CTT DIR3 XLSX exports (`--from-local`, `Listado Unidades *.xlsx`).
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from common.db_loader import InvestigationLoader
from common.normalize import (
    infer_admin_level_from_dir3,
    normalize_dir3,
    normalize_name,
    normalize_nif,
    nuts_to_ccaa,
    nuts_to_province,
    province_to_ccaa,
)
from common.paths import output_dir, raw_dir

log = logging.getLogger(__name__)

PIPELINE = "organisms"

MUNICIPIOS_URL = (
    "https://raw.githubusercontent.com/BquantFinance/"
    "Administracion-fuentes-publicas/main/datos/municipios.csv"
)
FACE_RELATIONS_URL = "https://proveedores.face.gob.es/api/v1/relations.csv"

BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,application/xml,text/plain,*/*",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

_WAF_SIGNATURES = (
    b"<!doctype html",
    b"<html",
    b"<title>403 forbidden",
    b"access denied",
    b"just a moment",
    b"request rejected",
    b"the requested url was rejected",
)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_strict(
    url: str,
    target: Path,
    *,
    headers: dict[str, str] | None = None,
    timeout: tuple[int, int] = (30, 180),
    expect_non_html: bool = True,
) -> Path:
    """
    Stream a download to disk, failing loudly on HTTP non-200, empty payloads,
    or HTML WAF error pages returning HTTP 200.
    """
    log.info("Downloading %s -> %s", url, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    req_headers = headers or BROWSER_HEADERS

    try:
        try:
            import requests  # type: ignore

            with requests.get(
                url,
                headers=req_headers,
                stream=True,
                timeout=timeout,
            ) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if expect_non_html and "text/html" in ctype:
                    raise ValueError(
                        f"Unexpected text/html Content-Type from {url} (possible WAF/error page)"
                    )
                first_chunk = b""
                total_bytes = 0
                with partial.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1 << 20):
                        if not chunk:
                            continue
                        if not first_chunk:
                            first_chunk = chunk[:1024].lstrip().lower()
                            if expect_non_html and any(sig in first_chunk for sig in _WAF_SIGNATURES):
                                raise ValueError(
                                    f"Received HTML/WAF error payload instead of data from {url}"
                                )
                        fh.write(chunk)
                        total_bytes += len(chunk)
                if total_bytes == 0:
                    raise ValueError(f"Empty response body from {url}")
        except ImportError:
            import httpx

            with httpx.stream(
                "GET",
                url,
                headers=req_headers,
                follow_redirects=True,
                timeout=timeout[1],
            ) as resp:
                resp.raise_for_status()
                ctype = (resp.headers.get("content-type") or "").lower()
                if expect_non_html and "text/html" in ctype:
                    raise ValueError(
                        f"Unexpected text/html Content-Type from {url} (possible WAF/error page)"
                    )
                first_chunk = b""
                total_bytes = 0
                with partial.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1 << 20):
                        if not chunk:
                            continue
                        if not first_chunk:
                            first_chunk = chunk[:1024].lstrip().lower()
                            if expect_non_html and any(sig in first_chunk for sig in _WAF_SIGNATURES):
                                raise ValueError(
                                    f"Received HTML/WAF error payload instead of data from {url}"
                                )
                        fh.write(chunk)
                        total_bytes += len(chunk)
                if total_bytes == 0:
                    raise ValueError(f"Empty response body from {url}")
    except BaseException:
        partial.unlink(missing_ok=True)
        raise

    partial.rename(target)
    return target


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    """Decode CSV preferring UTF-8-SIG (FACe serves UTF-8 despite ISO-8859-1 header)."""
    if raw_bytes.lstrip()[:200].lower().startswith((b"<!doctype html", b"<html")):
        raise ValueError("Input CSV file contains HTML/WAF content instead of CSV")
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw_bytes.decode("cp1252")


def parse_municipios_csv(path: Path) -> list[dict[str, Any]]:
    """Parse `BquantFinance/Administracion-fuentes-publicas` `datos/municipios.csv`."""
    text = _decode_csv_bytes(path.read_bytes())
    reader = csv.DictReader(io.StringIO(text))
    required = {"ine", "nombre", "dir3", "nif"}
    if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
        raise ValueError(
            f"Unexpected municipios.csv columns: {reader.fieldnames}; expected {sorted(required)}"
        )

    records: list[dict[str, Any]] = []
    for row in reader:
        ine_raw = (row.get("ine") or "").strip()
        nombre = (row.get("nombre") or "").strip()
        dir3 = normalize_dir3(row.get("dir3"))
        nif = normalize_nif(row.get("nif"))
        if not ine_raw or not nombre:
            continue
        ine_code = ine_raw.zfill(5)
        cpro = (row.get("cpro") or ine_code[:2]).strip().zfill(2)
        nuts3 = (row.get("nuts3") or "").strip().upper() or None
        ccaa = (row.get("ccaa") or "").strip().zfill(2) if (row.get("ccaa") or "").strip() else None
        if not ccaa:
            ccaa = province_to_ccaa(cpro) or nuts_to_ccaa(nuts3)

        norm_upper = normalize_name(nombre)
        if norm_upper.startswith(("AYUNTAMIENTO", "AJUNTAMENT", "CONCELLO", "UDALA", "CABO")):
            org_name = nombre
        else:
            org_name = f"Ayuntamiento de {nombre}"

        records.append(
            {
                "dir3_code": dir3,
                "nif": nif,
                "name": org_name,
                "alias_bare_name": nombre,
                "admin_level": "local",
                "organism_type": "Ayuntamiento",
                "parent_dir3": None,
                "ccaa_code": ccaa,
                "province_code": cpro or nuts_to_province(nuts3),
                "municipality_code": ine_code,
                "raw_ref": f"ine:{ine_code}",
            }
        )
    if not records:
        raise ValueError(f"Zero valid municipality records parsed from {path}")
    return records


def parse_face_relations_csv(path: Path, *, include_inactive: bool = False) -> list[dict[str, Any]]:
    """
    Parse FACe `relations.csv` (`;` separated) into deduplicated organism records
    preserving OC -> OG -> UT `parent_dir3` links.
    """
    text = _decode_csv_bytes(path.read_bytes())
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    expected = {
        "oficinaContableCodigoDir3",
        "organoGestorCodigoDir3",
        "unidadTramitadoraCodigoDir3",
    }
    if not reader.fieldnames or not expected.issubset(set(reader.fieldnames)):
        raise ValueError(
            f"Unexpected FACe relations.csv columns: {reader.fieldnames}"
        )

    by_dir3: dict[str, dict[str, Any]] = {}

    def _put(
        code_raw: str | None,
        name_raw: str | None,
        org_type: str,
        parent_raw: str | None,
    ) -> None:
        code = normalize_dir3(code_raw)
        name = (name_raw or "").strip()
        if not code or not name:
            return
        parent = normalize_dir3(parent_raw)
        if parent == code:
            parent = None

        existing = by_dir3.get(code)
        if existing is None:
            by_dir3[code] = {
                "dir3_code": code,
                "nif": None,
                "name": name,
                "admin_level": infer_admin_level_from_dir3(code),
                "organism_type": org_type,
                "parent_dir3": parent,
                "ccaa_code": None,
                "province_code": None,
                "municipality_code": None,
                "raw_ref": f"face:{code}",
            }
        else:
            if len(name) > len(existing["name"]):
                existing["name"] = name
            if not existing["parent_dir3"] and parent:
                existing["parent_dir3"] = parent

    for row in reader:
        activo = (row.get("activo") or "1").strip()
        if not include_inactive and activo not in ("1", "true", "True", "S", "SI"):
            continue
        oc_code = row.get("oficinaContableCodigoDir3")
        og_code = row.get("organoGestorCodigoDir3")
        ut_code = row.get("unidadTramitadoraCodigoDir3")
        _put(oc_code, row.get("oficinaContableNombre"), "Oficina Contable", None)
        _put(og_code, row.get("organoGestorNombre"), "Órgano Gestor", oc_code)
        _put(ut_code, row.get("unidadTramitadoraNombre"), "Unidad Tramitadora", og_code or oc_code)

    if not by_dir3:
        raise ValueError(f"Zero valid FACe DIR3 records parsed from {path}")

    # Emit OC (no parent) first, then OG, then UT so parent_id resolves smoothly
    records = list(by_dir3.values())
    priority = {"Oficina Contable": 0, "Órgano Gestor": 1, "Unidad Tramitadora": 2}
    records.sort(key=lambda r: (priority.get(r["organism_type"], 9), r["dir3_code"]))
    return records


def parse_dir3_xlsx(path: Path) -> list[dict[str, Any]]:
    """
    Parse official CTT DIR3 XLSX exports (`Listado Unidades *.xlsx`) using calamine.
    Supports both Spanish label headers and internal CTT column names.
    """
    import pandas as pd

    df = pd.read_excel(path, engine="calamine", dtype=str)
    if df.empty:
        raise ValueError(f"Empty DIR3 XLSX workbook: {path}")

    col_map: dict[str, str] = {}
    for col in df.columns:
        norm_col = normalize_name(str(col))
        col_map[norm_col] = col

    def _pick(*candidates: str) -> str | None:
        for cand in candidates:
            nc = normalize_name(cand)
            if nc in col_map:
                return col_map[nc]
        return None

    c_dir3 = _pick("C_ID_UD_ORGANICA", "CODIGO UNIDAD ORGANICA", "CODIGO DIR3", "DIR3")
    c_name = _pick("C_DNM_UD_ORGANICA", "DENOMINACION UNIDAD ORGANICA", "NOMBRE", "DENOMINACION")
    if not c_dir3 or not c_name:
        raise ValueError(
            f"Could not locate DIR3 code/name columns in {path}; columns={list(df.columns)}"
        )

    c_parent = _pick("C_ID_UD_ORGANICA_SUP", "CODIGO UNIDAD SUPERIOR", "UNID_SUP_DIR3", "PARENT_DIR3")
    c_nif = _pick("NIF", "CIF", "C_NIF")
    c_level = _pick("C_DESC_NIVEL_ADMIN", "NIVEL_ADMIN", "NIVEL ADMINISTRACION")
    c_prov = _pick("C_COD_PROV", "COD_PROVINCIA", "PROVINCIA")
    c_ccaa = _pick("C_COD_CA", "COD_CCAA", "CCAA")
    c_mun = _pick("C_COD_MUN", "COD_MUNICIPIO", "INE")
    c_type = _pick("C_DESC_TIPO_ENTIDAD", "TIPO_ENTIDAD", "TIPO")

    records: list[dict[str, Any]] = []
    for _, row in df.fillna("").iterrows():
        dir3 = normalize_dir3(row[c_dir3])
        name = str(row[c_name]).strip()
        if not dir3 or not name:
            continue
        nif = normalize_nif(row[c_nif]) if c_nif else None
        parent_dir3 = normalize_dir3(row[c_parent]) if c_parent else None
        if parent_dir3 == dir3:
            parent_dir3 = None
        mun = str(row[c_mun]).strip().zfill(5) if c_mun and str(row[c_mun]).strip().isdigit() else None
        prov = str(row[c_prov]).strip().zfill(2) if c_prov and str(row[c_prov]).strip().isdigit() else None
        ccaa = str(row[c_ccaa]).strip().zfill(2) if c_ccaa and str(row[c_ccaa]).strip().isdigit() else None

        lvl_raw = normalize_name(str(row[c_level])) if c_level else ""
        admin_level = infer_admin_level_from_dir3(dir3)
        if "ESTATAL" in lvl_raw or "AGE" in lvl_raw:
            admin_level = "age"
        elif "AUTONOM" in lvl_raw:
            admin_level = "ccaa"
        elif "LOCAL" in lvl_raw:
            admin_level = "local"
        elif "UNIVERS" in lvl_raw:
            admin_level = "universidad"

        records.append(
            {
                "dir3_code": dir3,
                "nif": nif,
                "name": name,
                "admin_level": admin_level,
                "organism_type": str(row[c_type]).strip() or None if c_type else None,
                "parent_dir3": parent_dir3,
                "ccaa_code": ccaa,
                "province_code": prov,
                "municipality_code": mun,
                "raw_ref": f"ctt:{path.name}:{dir3}",
            }
        )
    if not records:
        raise ValueError(f"Zero valid DIR3 records parsed from {path}")
    return records


def _load_records(
    loader: InvestigationLoader,
    *,
    source_id: str,
    records: list[dict[str, Any]],
    raw_path: Path,
    limit: int | None = None,
) -> tuple[str, int, int, int]:
    digest = _file_sha256(raw_path)
    run_id = loader.start_run(
        source_id=source_id,
        pipeline_name=PIPELINE,
        raw_path=raw_path,
        raw_sha256=digest,
    )
    read_count = 0
    upserted = 0
    skipped = 0
    try:
        subset = records[:limit] if limit is not None else records
        with loader.con:
            for rec in subset:
                read_count += 1
                try:
                    oid = loader.upsert_organism(
                        name=rec["name"],
                        source_id=source_id,
                        ingestion_run_id=run_id,
                        dir3_code=rec.get("dir3_code"),
                        nif=rec.get("nif"),
                        admin_level=rec.get("admin_level"),
                        organism_type=rec.get("organism_type"),
                        parent_dir3=rec.get("parent_dir3"),
                        ccaa_code=rec.get("ccaa_code"),
                        province_code=rec.get("province_code"),
                        municipality_code=rec.get("municipality_code"),
                        raw_ref=rec.get("raw_ref"),
                    )
                    bare = rec.get("alias_bare_name")
                    if bare and bare != rec["name"]:
                        loader.upsert_alias(
                            entity_kind="organism",
                            entity_id=oid,
                            alias_name=bare,
                            source_id=source_id,
                            identifier_type="ine_municipality_name",
                            identifier_value=rec.get("municipality_code"),
                        )
                    upserted += 1
                except Exception as exc:
                    skipped += 1
                    log.warning("Skipped organism record %s: %s", rec.get("dir3_code") or rec.get("name"), exc)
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
    return run_id, read_count, upserted, skipped


def export_organisms_parquet(loader: InvestigationLoader, retrieved: str, raw_ref_path: Path) -> Path:
    """Export `public_organisms` snapshot to processed/organisms/public_organisms.parquet + meta."""
    out_dir = output_dir(PIPELINE)
    rows = [
        dict(r)
        for r in loader.con.execute(
            """
            SELECT id, dir3_code, nif, name, name_norm, admin_level, organism_type,
                   parent_dir3, parent_id, territory_id, ccaa_code, province_code,
                   municipality_code, source_id, updated_at
            FROM public_organisms
            ORDER BY id
            """
        ).fetchall()
    ]
    cols = [
        "id", "dir3_code", "nif", "name", "name_norm", "admin_level", "organism_type",
        "parent_dir3", "parent_id", "territory_id", "ccaa_code", "province_code",
        "municipality_code", "source_id", "updated_at",
    ]
    schema = pa.schema([(c, pa.string()) for c in cols])
    table = pa.Table.from_pylist(rows, schema=schema)
    parquet_path = out_dir / "public_organisms.parquet"
    pq.write_table(table, parquet_path, compression="zstd")
    meta_path = out_dir / "public_organisms.meta.json"
    import json
    from datetime import datetime, timezone

    metadata = {
        "dataset": "public_organisms",
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "municipios_url": MUNICIPIOS_URL,
            "face_relations_url": FACE_RELATIONS_URL,
        },
        "raw": {
            "path": str(raw_ref_path),
            "bytes": raw_ref_path.stat().st_size,
            "sha256": _file_sha256(raw_ref_path),
        },
        "rows": table.num_rows,
    }
    meta_path.write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    return parquet_path


def run_organisms(
    *,
    db_path: Path | str | None = None,
    from_local: list[Path] | None = None,
    municipios_file: Path | None = None,
    face_file: Path | None = None,
    skip_municipios: bool = False,
    skip_face: bool = False,
    refresh: bool = False,
    limit: int | None = None,
    export_parquet: bool = True,
) -> dict[str, Any]:
    """Execute reproducible, idempotent organisms ingestion into investigation.sqlite."""
    retrieved = date.today().isoformat()
    rdir = raw_dir(PIPELINE, retrieved)
    summary: dict[str, Any] = {"runs": []}
    last_raw: Path | None = None

    with InvestigationLoader(db_path=db_path) as loader:
        if not skip_municipios:
            m_path = municipios_file or (rdir / "municipios.csv")
            if not m_path.exists() or (refresh and municipios_file is None):
                download_strict(MUNICIPIOS_URL, m_path)
            m_records = parse_municipios_csv(m_path)
            run_id, read_n, upserted_n, skipped_n = _load_records(
                loader,
                source_id="bquant_municipios",
                records=m_records,
                raw_path=m_path,
                limit=limit,
            )
            last_raw = m_path
            summary["runs"].append(
                {
                    "source_id": "bquant_municipios",
                    "run_id": run_id,
                    "read": read_n,
                    "upserted": upserted_n,
                    "skipped": skipped_n,
                }
            )

        if not skip_face:
            f_path = face_file or (rdir / "face_relations.csv")
            if not f_path.exists() or (refresh and face_file is None):
                download_strict(FACE_RELATIONS_URL, f_path)
            f_records = parse_face_relations_csv(f_path)
            run_id, read_n, upserted_n, skipped_n = _load_records(
                loader,
                source_id="dir3_face",
                records=f_records,
                raw_path=f_path,
                limit=limit,
            )
            last_raw = f_path
            summary["runs"].append(
                {
                    "source_id": "dir3_face",
                    "run_id": run_id,
                    "read": read_n,
                    "upserted": upserted_n,
                    "skipped": skipped_n,
                }
            )

        for local_path in from_local or []:
            lp = Path(local_path)
            if not lp.exists():
                raise FileNotFoundError(f"Local DIR3 file not found: {lp}")
            if lp.suffix.lower() in (".xlsx", ".xls"):
                ctt_records = parse_dir3_xlsx(lp)
                src_id = "dir3_ctt"
            elif lp.suffix.lower() == ".csv":
                # Auto-detect municipios.csv vs FACe CSV
                header = _decode_csv_bytes(lp.read_bytes()[:4096]).splitlines()[0]
                if "oficinaContableCodigoDir3" in header:
                    ctt_records = parse_face_relations_csv(lp)
                    src_id = "dir3_face"
                else:
                    ctt_records = parse_municipios_csv(lp)
                    src_id = "bquant_municipios"
            else:
                raise ValueError(f"Unsupported DIR3 local file format: {lp}")

            run_id, read_n, upserted_n, skipped_n = _load_records(
                loader,
                source_id=src_id,
                records=ctt_records,
                raw_path=lp,
                limit=limit,
            )
            last_raw = lp
            summary["runs"].append(
                {
                    "source_id": src_id,
                    "run_id": run_id,
                    "read": read_n,
                    "upserted": upserted_n,
                    "skipped": skipped_n,
                }
            )

        total_organisms = loader.con.execute("SELECT count(*) FROM public_organisms").fetchone()[0]
        summary["total_organisms"] = total_organisms
        if export_parquet and last_raw is not None:
            summary["parquet_path"] = str(export_organisms_parquet(loader, retrieved, last_raw))

    return summary
