"""
Public officials ingestion (`public_officials`):
1. BOE Section II.A (`boe_events` / live BOE II.A XML appointees & cessations).
2. Catalunya Socrata (`x9au-abcn` Alts càrrecs, `62n8-i8x7` Directius sector públic,
   `ut3h-wvbc` Directius entitats subvencionades).
3. Portal de Transparencia AGE (`transparencia.gob.es` CSV/XLSX/JSON exports including
   remuneration and post-cessation private activity authorizations).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

from common.db_loader import InvestigationLoader
from common.normalize import normalize_name
from common.paths import raw_dir

from ..borme_boe._http import HttpStatusError, bytes_sha256, fetch_and_cache, file_sha256
from ..borme_boe.boe_events import (
    BOE_SUMARIO_URL,
    BOE_XML_URL,
    _resolve_or_create_organism,
    parse_boe_document_xml,
    parse_boe_sumario_json,
)

log = logging.getLogger(__name__)

PIPELINE = "electoral_officials"

CAT_SOCRATA_ENDPOINTS: dict[str, tuple[str, str]] = {
    "x9au-abcn": (
        "https://analisi.transparenciacatalunya.cat/resource/x9au-abcn.json",
        "alto_cargo",
    ),
    "62n8-i8x7": (
        "https://analisi.transparenciacatalunya.cat/resource/62n8-i8x7.json",
        "directivo_publico",
    ),
    "ut3h-wvbc": (
        "https://analisi.transparenciacatalunya.cat/resource/ut3h-wvbc.json",
        "directivo_publico",
    ),
}


def _parse_money(val: Any) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = re.sub(r"[^\d,.\-]", "", str(val).strip())
    if not s:
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return float(s)
    except ValueError:
        return None


def _infer_boe_role_category(role_title: str, doc_title: str = "") -> str:
    txt = normalize_name(f"{role_title} {doc_title}")
    if any(
        k in txt
        for k in (
            "MINISTRO",
            "MINISTRA",
            "SECRETARIO DE ESTADO",
            "SECRETARIA DE ESTADO",
            "SUBSECRETARIO",
            "SUBSECRETARIA",
            "DIRECTOR GENERAL",
            "DIRECTORA GENERAL",
            "DELEGADO DEL GOBIERNO",
            "DELEGADA DEL GOBIERNO",
            "PRESIDENTE",
            "PRESIDENTA",
            "SECRETARIO GENERAL",
            "SECRETARIA GENERAL",
        )
    ):
        return "alto_cargo"
    if "LIBRE DESIGNACION" in txt:
        return "libre_designacion"
    if "EVENTUAL" in txt:
        return "eventual"
    return "cargo_administracion"


def parse_catalunya_officials_rows(
    rows: list[dict[str, Any]],
    *,
    dataset_id: str = "x9au-abcn",
    default_category: str = "alto_cargo",
) -> list[dict[str, Any]]:
    """Normalize Catalunya Socrata rows (`x9au-abcn`, `62n8-i8x7`, `ut3h-wvbc`)."""
    out: list[dict[str, Any]] = []
    for row in rows:
        name = (
            row.get("cognoms_nom")
            or row.get("cognoms_i_nom")
            or row.get("nom_i_cognoms")
            or row.get("persona")
            or row.get("nom")
        )
        name_str = str(name or "").strip()
        if not name_str or name_str.upper() in ("N/A", "NA", "NONE", "-"):
            continue

        role = (
            row.get("denominacio_lloc")
            or row.get("denominaci_del_lloc")
            or row.get("c_rrec")
            or row.get("carrec")
            or "Alt càrrec / Directiu"
        )
        role_str = str(role or "").strip()
        if not role_str or role_str.upper() == "N/A":
            role_str = "Directiu entitat"

        org_name = (
            row.get("entitat")
            or row.get("departament")
            or row.get("unitat")
            or row.get("empresa")
            or "Generalitat de Catalunya"
        )
        rem_raw = (
            row.get("retribucio_anual_prevista")
            or row.get("retribuci_fixa_anual_prevista")
            or row.get("retribucions_anuals")
        )
        start_raw = row.get("data_nomenament") or row.get("data_d_inici") or row.get("data_d_actualitzaci_")
        end_raw = row.get("data_cessament") or row.get("data_fi")
        start_date = str(start_raw)[:10] if start_raw else None
        end_date = str(end_raw)[:10] if end_raw else None
        is_active = 0 if end_date else 1

        out.append(
            {
                "full_name_raw": name_str,
                "role_title": role_str,
                "role_category": default_category,
                "organism_name": str(org_name).strip(),
                "start_date": start_date,
                "end_date": end_date,
                "is_active": is_active,
                "annual_remuneration": _parse_money(rem_raw),
                "post_cessation_activity": None,
                "source_url": f"https://analisi.transparenciacatalunya.cat/resource/{dataset_id}.json",
            }
        )
    return out


def parse_transparencia_csv_rows(path: Path) -> list[dict[str, Any]]:
    """
    Parse Portal de Transparencia AGE exports (`retribuciones`, `autorizaciones_ind`)
    in CSV, JSON, or XLSX format.
    """
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_bytes())
        rows = data if isinstance(data, list) else data.get("records") or data.get("results") or []
    elif suffix in (".xlsx", ".xls"):
        import pandas as pd  # type: ignore

        try:
            df = pd.read_excel(path, engine="calamine", dtype=str)
        except Exception:
            df = pd.read_excel(path, dtype=str)
        rows = df.fillna("").to_dict(orient="records")
    else:
        raw = path.read_bytes()
        for enc in ("utf-8-sig", "cp1252", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("latin-1", errors="replace")
        # Detect delimiter
        first_line = text.splitlines()[0] if text.splitlines() else ""
        delim = ";" if first_line.count(";") > first_line.count(",") else ","
        rows = list(csv.DictReader(io.StringIO(text), delimiter=delim))

    out: list[dict[str, Any]] = []
    for row in rows:
        norm_row = {normalize_name(str(k)): v for k, v in row.items()}
        name = (
            norm_row.get("NOMBRE Y APELLIDOS")
            or norm_row.get("APELLIDOS Y NOMBRE")
            or norm_row.get("NOMBRE COMPLETO")
            or norm_row.get("ALTO CARGO")
            or norm_row.get("NOMBRE")
        )
        if not name or not str(name).strip():
            continue
        role = (
            norm_row.get("CARGO")
            or norm_row.get("DENOMINACION DEL PUESTO")
            or norm_row.get("PUESTO")
            or "Alto Cargo AGE"
        )
        org = (
            norm_row.get("ORGANISMO")
            or norm_row.get("MINISTERIO")
            or norm_row.get("CENTRO DIRECTIVO")
            or norm_row.get("DEPARTAMENTO")
            or "Administración General del Estado"
        )
        rem = (
            norm_row.get("RETRIBUCION ANUAL")
            or norm_row.get("RETRIBUCION")
            or norm_row.get("IMPORTE")
        )
        start_d = norm_row.get("FECHA NOMBRAMIENTO") or norm_row.get("FECHA INICIO")
        end_d = norm_row.get("FECHA CESE") or norm_row.get("FECHA FIN")
        post_act = (
            norm_row.get("ACTIVIDAD PRIVADA AUTORIZADA")
            or norm_row.get("ENTIDAD PRIVADA")
            or norm_row.get("EMPRESA DESTINO")
            or norm_row.get("ACTIVIDAD")
        )
        post_str = str(post_act).strip() if post_act and str(post_act).strip() else None
        is_active = 0 if (end_d or post_str) else 1

        out.append(
            {
                "full_name_raw": str(name).strip(),
                "role_title": str(role).strip(),
                "role_category": "alto_cargo",
                "organism_name": str(org).strip(),
                "start_date": str(start_d).strip()[:10] if start_d and str(start_d).strip() else None,
                "end_date": str(end_d).strip()[:10] if end_d and str(end_d).strip() else None,
                "is_active": is_active,
                "annual_remuneration": _parse_money(rem),
                "post_cessation_activity": post_str,
                "source_url": "https://transparencia.gob.es/",
            }
        )
    return out


def _persist_officials(
    loader: InvestigationLoader,
    officials: list[dict[str, Any]],
    *,
    source_id: str,
    run_id: str,
    default_territory_id: str | None = None,
    default_admin_level: str = "age",
) -> tuple[int, int]:
    upserted = 0
    skipped = 0
    for rec in officials:
        try:
            pid = loader.upsert_person(
                source_id=source_id,
                ingestion_run_id=run_id,
                full_name=rec["full_name_raw"],
                is_deanonymized=1,
                deanonymized_method="native",
            )
            org_name = rec.get("organism_name")
            org_id = rec.get("organism_id")
            if not org_id and org_name:
                org_id = _resolve_or_create_organism(
                    loader,
                    org_name,
                    source_id=source_id,
                    run_id=run_id,
                )
            terr_id = rec.get("territory_id") or default_territory_id
            if not terr_id and rec.get("localidad"):
                terr_id = loader.resolve_territory_id(name=rec["localidad"])
            if not terr_id:
                terr_id = loader.resolve_territory_id(nuts_code="ES")

            loader.upsert_public_official(
                person_id=pid,
                full_name_raw=rec["full_name_raw"],
                role_title=rec["role_title"],
                role_category=rec["role_category"],
                source_id=source_id,
                ingestion_run_id=run_id,
                organism_id=org_id,
                territory_id=terr_id,
                start_date=rec.get("start_date"),
                end_date=rec.get("end_date"),
                is_active=rec.get("is_active", 1),
                annual_remuneration=rec.get("annual_remuneration"),
                post_cessation_activity=rec.get("post_cessation_activity"),
                boe_event_id=rec.get("boe_event_id"),
                source_url=rec.get("source_url"),
            )
            upserted += 1
        except Exception as exc:
            skipped += 1
            log.warning("Skipped public official %s: %s", rec.get("full_name_raw"), exc)
    return upserted, skipped


def ingest_officials_boe(
    db_path: Path | str | None = None,
    *,
    limit: int = 50,
    fetch_live_if_empty: bool = True,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    Extract public officials from BOE Section II.A (`boe_events` in DB or live BOE API).
    """
    today_dir = raw_dir(PIPELINE, date.today().isoformat())

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id="boe_api",
            pipeline_name=PIPELINE,
            raw_path=today_dir,
            meta={"mode": "boe_2a_officials", "limit": limit},
        )
        read_count = 0
        upserted = 0
        skipped = 0
        payload_hasher = hashlib.sha256()
        hashed_any = False

        try:
            boe_rows = [
                dict(r)
                for r in loader.con.execute(
                    """
                    SELECT id, boe_id, published_at, title, department_name, organism_id, territory_id, source_url
                    FROM boe_events
                    WHERE gazette = 'BOE' AND section IN ('2A', 'II.A')
                    ORDER BY published_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            ]

            if not boe_rows and fetch_live_if_empty:
                ymd = date.today().strftime("%Y%m%d")
                for offset in range(4):
                    d_str = date.fromordinal(date.today().toordinal() - offset).strftime("%Y%m%d")
                    try:
                        raw_bytes = fetch_and_cache(
                            BOE_SUMARIO_URL.format(ymd=d_str),
                            today_dir / f"boe_sumario_{d_str}.json",
                            accept="application/json",
                            refresh=refresh,
                        )
                        payload_hasher.update(raw_bytes)
                        hashed_any = True
                        events = [
                            ev
                            for ev in parse_boe_sumario_json(raw_bytes)
                            if ev["section"] == "2A"
                        ][:limit]
                        for ev in events:
                            boe_rows.append(
                                {
                                    "id": ev["event_id"],
                                    "boe_id": ev["boe_id"],
                                    "published_at": ev["published_at"],
                                    "title": ev["title"],
                                    "department_name": ev["department_name"],
                                    "organism_id": None,
                                    "territory_id": None,
                                    "source_url": ev["source_url"],
                                }
                            )
                        if boe_rows:
                            break
                    except HttpStatusError as exc:
                        if exc.status_code == 404:
                            continue
                        raise

            officials: list[dict[str, Any]] = []
            for ev in boe_rows:
                bid = ev.get("boe_id")
                if not bid:
                    continue
                xml_url = BOE_XML_URL.format(boe_id=bid)
                xml_path = today_dir / f"{bid}.xml"
                try:
                    xml_bytes = fetch_and_cache(
                        xml_url,
                        xml_path,
                        accept="application/xml,text/xml",
                        refresh=refresh,
                    )
                except HttpStatusError as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                payload_hasher.update(xml_bytes)
                hashed_any = True
                doc = parse_boe_document_xml(xml_bytes)
                # Ensure boe_event exists if fetched directly
                ev_id = ev["id"]
                if not loader.entity_exists("boe_event", ev_id):
                    org_id = _resolve_or_create_organism(
                        loader,
                        doc.get("departamento") or ev.get("department_name"),
                        source_id="boe_api",
                        run_id=run_id,
                    )
                    ev_id = loader.upsert_boe_event(
                        event_id=ev_id,
                        gazette="BOE",
                        section="2A",
                        published_at=doc.get("published_at") or ev["published_at"],
                        boe_id=bid,
                        title=doc.get("titulo") or ev["title"],
                        department_name=doc.get("departamento") or ev.get("department_name"),
                        organism_id=org_id,
                        territory_id=loader.resolve_territory_id(nuts_code="ES"),
                        event_type="nombramiento",
                        summary_text=doc.get("summary_text"),
                        source_url=ev.get("source_url") or xml_url,
                        source_id="boe_api",
                        ingestion_run_id=run_id,
                    )
                for app in doc.get("appointees") or []:
                    is_active = app.get("is_active", 1)
                    officials.append(
                        {
                            "full_name_raw": app["full_name"],
                            "role_title": app["role_title"],
                            "role_category": _infer_boe_role_category(app["role_title"], doc.get("titulo") or ""),
                            "organism_id": ev.get("organism_id"),
                            "organism_name": doc.get("departamento") or ev.get("department_name"),
                            "territory_id": ev.get("territory_id"),
                            "localidad": app.get("localidad"),
                            "start_date": (doc.get("published_at") or ev["published_at"]) if is_active else None,
                            "end_date": (doc.get("published_at") or ev["published_at"]) if not is_active else None,
                            "is_active": is_active,
                            "boe_event_id": ev_id,
                            "source_url": ev.get("source_url") or xml_url,
                        }
                    )

            subset = officials[:limit] if limit else officials
            read_count = len(subset)
            with loader.con:
                upserted, skipped = _persist_officials(
                    loader,
                    subset,
                    source_id="boe_api",
                    run_id=run_id,
                )

            if not hashed_any:
                payload_hasher.update(json.dumps(subset, sort_keys=True, ensure_ascii=False).encode("utf-8"))
            run_sha256 = payload_hasher.hexdigest()

            loader.finish_run(
                run_id,
                records_read=read_count,
                records_upserted=upserted,
                records_skipped=skipped,
                raw_sha256=run_sha256,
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
        "read": read_count,
        "upserted": upserted,
        "skipped": skipped,
    }


def ingest_officials_catalunya(
    db_path: Path | str | None = None,
    *,
    datasets: tuple[str, ...] = ("x9au-abcn", "62n8-i8x7", "ut3h-wvbc"),
    limit: int = 100,
    refresh: bool = False,
) -> dict[str, Any]:
    """Ingest Catalunya Socrata public officials datasets (`x9au-abcn`, `62n8-i8x7`, `ut3h-wvbc`)."""
    today_dir = raw_dir(PIPELINE, date.today().isoformat())

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id="cat_alts_carrecs",
            pipeline_name=PIPELINE,
            raw_path=today_dir,
            meta={"datasets": list(datasets), "limit": limit},
        )
        read_count = 0
        upserted = 0
        skipped = 0
        last_sha: str | None = None

        try:
            all_records: list[dict[str, Any]] = []
            per_ds_limit = max(1, limit // max(len(datasets), 1)) if limit else 500
            for ds in datasets:
                if ds not in CAT_SOCRATA_ENDPOINTS:
                    raise ValueError(f"Unknown Catalunya Socrata dataset: {ds}")
                base_url, default_cat = CAT_SOCRATA_ENDPOINTS[ds]
                url = f"{base_url}?$limit={per_ds_limit}"
                raw_path = today_dir / f"cat_{ds}.json"
                raw_bytes = fetch_and_cache(
                    url,
                    raw_path,
                    accept="application/json",
                    refresh=refresh,
                )
                last_sha = bytes_sha256(raw_bytes)
                rows = json.loads(raw_bytes)
                if not isinstance(rows, list):
                    raise ValueError(f"Unexpected Socrata payload from {url}")
                all_records.extend(
                    parse_catalunya_officials_rows(rows, dataset_id=ds, default_category=default_cat)
                )

            subset = all_records[:limit] if limit else all_records
            read_count = len(subset)
            cat_territory = loader.resolve_territory_id(ccaa_code="09")
            with loader.con:
                upserted, skipped = _persist_officials(
                    loader,
                    subset,
                    source_id="cat_alts_carrecs",
                    run_id=run_id,
                    default_territory_id=cat_territory,
                    default_admin_level="ccaa",
                )

            loader.finish_run(
                run_id,
                records_read=read_count,
                records_upserted=upserted,
                records_skipped=skipped,
                raw_sha256=last_sha,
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
        "source_id": "cat_alts_carrecs",
        "run_id": run_id,
        "read": read_count,
        "upserted": upserted,
        "skipped": skipped,
    }


def ingest_officials_local(
    local_path: Path | str,
    *,
    db_path: Path | str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Ingest local Portal de Transparencia AGE (CSV/XLSX/JSON) or Catalunya Socrata JSON files."""
    path = Path(local_path)
    if not path.exists():
        raise FileNotFoundError(f"Local officials file not found: {path}")

    records = parse_transparencia_csv_rows(path)
    subset = records[:limit] if limit is not None else records
    digest = file_sha256(path)

    with InvestigationLoader(db_path=db_path) as loader:
        run_id = loader.start_run(
            source_id="transparencia_age",
            pipeline_name=PIPELINE,
            raw_path=path,
            raw_sha256=digest,
        )
        try:
            with loader.con:
                upserted, skipped = _persist_officials(
                    loader,
                    subset,
                    source_id="transparencia_age",
                    run_id=run_id,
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
        "source_id": "transparencia_age",
        "run_id": run_id,
        "read": len(subset),
        "upserted": upserted,
        "skipped": skipped,
    }
