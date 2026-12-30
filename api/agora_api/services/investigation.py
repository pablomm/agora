"""Read-only and controlled-write service layer over `investigation.sqlite`."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agora_api.investigation import agents, db as inv_db, scheduler, weak_links, web_research
from agora_api.investigation.config import get_investigation_db_path
from agora_api.investigation.sandbox import VALID_RECORD_TABLES
from agora_api.services.db import NotFound

CCAA_NAMES: dict[str, str] = {
    "01": "Andalucía",
    "02": "Aragón",
    "03": "Asturias, Principado de",
    "04": "Balears, Illes",
    "05": "Canarias",
    "06": "Cantabria",
    "07": "Castilla y León",
    "08": "Castilla-La Mancha",
    "09": "Cataluña",
    "10": "Comunitat Valenciana",
    "11": "Extremadura",
    "12": "Galicia",
    "13": "Madrid, Comunidad de",
    "14": "Murcia, Región de",
    "15": "Navarra, Comunidad Foral de",
    "16": "País Vasco",
    "17": "Rioja, La",
    "18": "Ceuta",
    "19": "Melilla",
}

_VALID_ALERT_STATUSES = frozenset({"new", "investigated", "confirmed", "dismissed"})
_VALID_JOB_TYPES = frozenset({"ingest_and_link", "agent_sweep", "investigate_pending_alerts"})

_KIND_ALIASES: dict[str, str] = {
    "organism": "organism",
    "organisms": "organism",
    "public_organism": "organism",
    "public_organisms": "organism",
    "organismo": "organism",
    "organismos": "organism",
    "company": "company",
    "companies": "company",
    "empresa": "company",
    "empresas": "company",
    "person": "person",
    "people": "person",
    "persona": "person",
    "personas": "person",
    "territory": "territory",
    "territories": "territory",
    "territorio": "territory",
    "territorios": "territory",
    "contract": "contract",
    "contracts": "contract",
    "contrato": "contract",
    "contratos": "contract",
    "subsidy": "subsidy",
    "subsidies": "subsidy",
    "subvencion": "subsidy",
    "subvenciones": "subsidy",
    "boe": "boe_event",
    "boe_event": "boe_event",
    "boe_events": "boe_event",
    "borme": "boe_event",
    "electoral": "electoral_candidacy",
    "electoral_candidacy": "electoral_candidacy",
    "electoral_candidacies": "electoral_candidacy",
    "candidacy": "electoral_candidacy",
    "candidacies": "electoral_candidacy",
    "official": "public_official",
    "officials": "public_official",
    "public_official": "public_official",
    "public_officials": "public_official",
    "cargo": "public_official",
    "cargos": "public_official",
}

_SEARCH_KIND_ALIASES: dict[str, str] = {
    **_KIND_ALIASES,
    "contract": "contract",
    "contracts": "contract",
    "contrato": "contract",
    "contratos": "contract",
    "subsidy": "subsidy",
    "subsidies": "subsidy",
    "subvencion": "subsidy",
    "subvenciones": "subsidy",
    "boe": "boe_event",
    "boe_event": "boe_event",
    "boe_events": "boe_event",
    "borme": "boe_event",
    "official": "public_official",
    "officials": "public_official",
    "public_official": "public_official",
    "public_officials": "public_official",
    "electoral": "electoral_candidacy",
    "electoral_candidacy": "electoral_candidacy",
    "electoral_candidacies": "electoral_candidacy",
    "alert": "alert",
    "alerts": "alert",
    "alerta": "alert",
    "alertas": "alert",
}

_AGENT_THREADS: dict[str, threading.Thread] = {}
_AGENT_THREADS_LOCK = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return default


def _fold_ascii(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def _open_ro() -> sqlite3.Connection | None:
    db_path = get_investigation_db_path()
    if not db_path.exists():
        return None
    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        has_schema = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'"
        ).fetchone()
    except sqlite3.DatabaseError:
        con.close()
        return None
    if not has_schema:
        con.close()
        return None
    return con


def _ensure_rw_db() -> Path:
    db_path = get_investigation_db_path()
    if not db_path.exists():
        inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)
        return db_path
    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        has_schema = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sources'"
        ).fetchone()
    finally:
        con.close()
    if not has_schema:
        inv_db.init_db(db_path, seed_sources=True, sync_territories_data=False)
    return db_path


def _normalize_dossier_kind(kind: str) -> str:
    norm = _KIND_ALIASES.get(kind.strip().lower())
    if not norm:
        raise ValueError(
            f"Unsupported entity kind {kind!r}; expected one of "
            "organism, company, person, territory, contract, subsidy, "
            "boe_event, electoral_candidacy, public_official"
        )
    return norm


def _empty_summary() -> dict[str, Any]:
    return {
        "db_exists": False,
        "counts": {
            "public_organisms": 0,
            "companies": 0,
            "people": 0,
            "contracts": 0,
            "tender_documents": 0,
            "subsidies": 0,
            "boe_events": 0,
            "electoral_candidacies": 0,
            "public_officials": 0,
            "entity_links_direct": 0,
            "entity_links_weak": 0,
            "alerts_total": 0,
            "alerts_new": 0,
            "alerts_investigated": 0,
            "alerts_confirmed": 0,
            "web_sources": 0,
        },
        "last_agent_run": None,
        "last_ingestion_at": None,
    }


def get_summary() -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return _empty_summary()
    try:
        counts: dict[str, int] = {}
        for tbl in (
            "public_organisms",
            "companies",
            "people",
            "contracts",
            "tender_documents",
            "subsidies",
            "boe_events",
            "electoral_candidacies",
            "public_officials",
        ):
            counts[tbl] = int(con.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0])

        counts["entity_links_direct"] = int(
            con.execute(
                "SELECT count(*) FROM entity_links WHERE link_kind = 'direct'"
            ).fetchone()[0]
        )
        counts["entity_links_weak"] = int(
            con.execute(
                "SELECT count(*) FROM entity_links WHERE link_kind = 'inferred_weak'"
            ).fetchone()[0]
        )

        alert_rows = con.execute(
            "SELECT status, count(*) AS cnt FROM investigation_alerts GROUP BY status"
        ).fetchall()
        status_map = {r["status"]: int(r["cnt"]) for r in alert_rows}
        counts["alerts_total"] = sum(status_map.values())
        counts["alerts_new"] = status_map.get("new", 0)
        counts["alerts_investigated"] = status_map.get("investigated", 0)
        counts["alerts_confirmed"] = status_map.get("confirmed", 0)
        counts["web_sources"] = int(
            con.execute("SELECT count(*) FROM alert_web_sources").fetchone()[0]
        )

        last_run_row = con.execute(
            "SELECT * FROM agent_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        last_agent_run = dict(last_run_row) if last_run_row else None

        last_ing_row = con.execute(
            "SELECT max(COALESCE(finished_at, started_at)) AS ts FROM ingestion_runs"
        ).fetchone()
        last_ingestion_at = last_ing_row["ts"] if last_ing_row else None

        return {
            "db_exists": True,
            "counts": counts,
            "last_agent_run": last_agent_run,
            "last_ingestion_at": last_ingestion_at,
        }
    finally:
        con.close()


def _empty_coverage() -> dict[str, Any]:
    territorial = [
        {
            "ccaa_code": code,
            "ccaa_name": name,
            "territory_id": f"es:ine:ccaa:{code}",
            "procurement_count": 0,
            "subsidies_count": 0,
            "organisms_count": 0,
            "status": "pending",
        }
        for code, name in sorted(CCAA_NAMES.items())
    ]
    return {
        "sources": [],
        "territorial_coverage": territorial,
        "recent_runs": [],
    }


def get_coverage() -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return _empty_coverage()
    try:
        sources = [
            dict(r)
            for r in con.execute(
                "SELECT * FROM sources ORDER BY domain, scope, COALESCE(ccaa_code, ''), id"
            ).fetchall()
        ]

        terr_names = {
            r["code"]: r["name"]
            for r in con.execute(
                "SELECT code, name FROM territories WHERE level = 'autonomous_community'"
            ).fetchall()
        }

        proc_counts = {
            r["ccaa"]: int(r["cnt"])
            for r in con.execute(
                """
                SELECT COALESCE(c.ccaa_code, t.ccaa_code) AS ccaa, count(*) AS cnt
                FROM contracts c
                LEFT JOIN territories t ON t.id = c.territory_id
                WHERE COALESCE(c.ccaa_code, t.ccaa_code) IS NOT NULL
                GROUP BY 1
                """
            ).fetchall()
        }
        sub_counts = {
            r["ccaa"]: int(r["cnt"])
            for r in con.execute(
                """
                SELECT COALESCE(s.ccaa_code, t.ccaa_code) AS ccaa, count(*) AS cnt
                FROM subsidies s
                LEFT JOIN territories t ON t.id = s.territory_id
                WHERE COALESCE(s.ccaa_code, t.ccaa_code) IS NOT NULL
                GROUP BY 1
                """
            ).fetchall()
        }
        org_counts = {
            r["ccaa"]: int(r["cnt"])
            for r in con.execute(
                """
                SELECT COALESCE(o.ccaa_code, t.ccaa_code) AS ccaa, count(*) AS cnt
                FROM public_organisms o
                LEFT JOIN territories t ON t.id = o.territory_id
                WHERE COALESCE(o.ccaa_code, t.ccaa_code) IS NOT NULL
                GROUP BY 1
                """
            ).fetchall()
        }

        sources_by_ccaa: dict[str, list[dict[str, Any]]] = {}
        for s in sources:
            if s.get("ccaa_code"):
                sources_by_ccaa.setdefault(s["ccaa_code"], []).append(s)

        territorial_coverage: list[dict[str, Any]] = []
        for code, default_name in sorted(CCAA_NAMES.items()):
            p_cnt = proc_counts.get(code, 0)
            s_cnt = sub_counts.get(code, 0)
            o_cnt = org_counts.get(code, 0)
            ccaa_sources = sources_by_ccaa.get(code, [])
            statuses = {s["coverage_status"] for s in ccaa_sources}

            if "full_direct" in statuses or (p_cnt > 0 and s_cnt > 0 and ccaa_sources):
                cov_status = "full_direct"
            elif "partial_direct" in statuses or (
                any(s.get("last_synced_at") for s in ccaa_sources) and (p_cnt > 0 or s_cnt > 0)
            ):
                cov_status = "partial_direct"
            elif p_cnt > 0 or s_cnt > 0:
                cov_status = "aggregated"
            elif o_cnt > 0:
                cov_status = "organisms_only"
            elif "unavailable_with_reason" in statuses:
                cov_status = "unavailable_with_reason"
            else:
                cov_status = "configured" if ccaa_sources else "pending"

            territorial_coverage.append(
                {
                    "ccaa_code": code,
                    "ccaa_name": terr_names.get(code, default_name),
                    "territory_id": f"es:ine:ccaa:{code}",
                    "procurement_count": p_cnt,
                    "subsidies_count": s_cnt,
                    "organisms_count": o_cnt,
                    "status": cov_status,
                }
            )

        recent_runs = [
            dict(r)
            for r in con.execute(
                """
                SELECT ir.*, s.name AS source_name, s.domain, s.scope, s.ccaa_code
                FROM ingestion_runs ir
                LEFT JOIN sources s ON s.id = ir.source_id
                ORDER BY ir.started_at DESC
                LIMIT 40
                """
            ).fetchall()
        ]

        return {
            "sources": sources,
            "territorial_coverage": territorial_coverage,
            "recent_runs": recent_runs,
        }
    finally:
        con.close()


def _safe_fts_query(q: str) -> str | None:
    tokens = re.findall(r"[0-9A-Za-zÀ-ÖØ-öø-ÿ]+", q)
    if not tokens:
        return None
    parts = [f'"{tok}"*' if len(tok) >= 3 else f'"{tok}"' for tok in tokens[:8]]
    return " AND ".join(parts)


def _item_matches_ccaa(con: sqlite3.Connection, kind: str, eid: str, ccaa: str) -> bool:
    if kind == "organism":
        row = con.execute(
            """
            SELECT 1 FROM public_organisms o
            LEFT JOIN territories t ON t.id = o.territory_id
            WHERE o.id = ? AND COALESCE(o.ccaa_code, t.ccaa_code) = ?
            """,
            (eid, ccaa),
        ).fetchone()
        return row is not None
    if kind == "company":
        row = con.execute(
            """
            SELECT 1 FROM companies c
            LEFT JOIN territories t ON t.id = c.territory_id
            WHERE c.id = ? AND (
                t.ccaa_code = ?
                OR EXISTS (SELECT 1 FROM contracts ctr WHERE ctr.winner_company_id = c.id AND ctr.ccaa_code = ?)
                OR EXISTS (SELECT 1 FROM subsidies sub WHERE sub.beneficiary_company_id = c.id AND sub.ccaa_code = ?)
            )
            """,
            (eid, ccaa, ccaa, ccaa),
        ).fetchone()
        return row is not None
    if kind == "contract":
        row = con.execute(
            """
            SELECT 1 FROM contracts c
            LEFT JOIN territories t ON t.id = c.territory_id
            WHERE c.id = ? AND COALESCE(c.ccaa_code, t.ccaa_code) = ?
            """,
            (eid, ccaa),
        ).fetchone()
        return row is not None
    if kind == "subsidy":
        row = con.execute(
            """
            SELECT 1 FROM subsidies s
            LEFT JOIN territories t ON t.id = s.territory_id
            WHERE s.id = ? AND COALESCE(s.ccaa_code, t.ccaa_code) = ?
            """,
            (eid, ccaa),
        ).fetchone()
        return row is not None
    if kind == "boe_event":
        row = con.execute(
            """
            SELECT 1 FROM boe_events b
            LEFT JOIN territories t ON t.id = b.territory_id
            WHERE b.id = ? AND t.ccaa_code = ?
            """,
            (eid, ccaa),
        ).fetchone()
        return row is not None
    if kind == "electoral_candidacy":
        row = con.execute(
            """
            SELECT 1 FROM electoral_candidacies e
            LEFT JOIN territories t ON t.id = e.territory_id
            WHERE e.id = ? AND t.ccaa_code = ?
            """,
            (eid, ccaa),
        ).fetchone()
        return row is not None
    if kind == "public_official":
        row = con.execute(
            """
            SELECT 1 FROM public_officials p
            LEFT JOIN territories t ON t.id = p.territory_id
            LEFT JOIN public_organisms o ON o.id = p.organism_id
            WHERE p.id = ? AND COALESCE(t.ccaa_code, o.ccaa_code) = ?
            """,
            (eid, ccaa),
        ).fetchone()
        return row is not None
    if kind == "person":
        row = con.execute(
            """
            SELECT 1 FROM people p
            WHERE p.id = ? AND (
                EXISTS (SELECT 1 FROM electoral_candidacies e JOIN territories t ON t.id = e.territory_id WHERE e.person_id = p.id AND t.ccaa_code = ?)
                OR EXISTS (SELECT 1 FROM public_officials po LEFT JOIN territories t ON t.id = po.territory_id LEFT JOIN public_organisms o ON o.id = po.organism_id WHERE po.person_id = p.id AND COALESCE(t.ccaa_code, o.ccaa_code) = ?)
                OR EXISTS (SELECT 1 FROM company_roles cr JOIN companies c ON c.id = cr.company_id LEFT JOIN territories t ON t.id = c.territory_id WHERE cr.person_id = p.id AND t.ccaa_code = ?)
            )
            """,
            (eid, ccaa, ccaa, ccaa),
        ).fetchone()
        return row is not None
    if kind == "alert":
        row = con.execute(
            """
            SELECT 1 FROM alert_evidence_records ev
            LEFT JOIN contracts c ON ev.record_table = 'contracts' AND c.id = ev.record_id
            LEFT JOIN subsidies s ON ev.record_table = 'subsidies' AND s.id = ev.record_id
            LEFT JOIN public_organisms o ON ev.record_table = 'public_organisms' AND o.id = ev.record_id
            WHERE ev.alert_id = ? AND (c.ccaa_code = ? OR s.ccaa_code = ? OR o.ccaa_code = ?)
            """,
            (eid, ccaa, ccaa, ccaa),
        ).fetchone()
        return row is not None
    return False


def search_investigation(
    q: str,
    kind: str | None = None,
    ccaa: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    clean_q = (q or "").strip()
    if not clean_q:
        return {"items": [], "total": 0}

    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0}

    norm_kind: str | None = None
    if kind and kind.strip():
        norm_kind = _SEARCH_KIND_ALIASES.get(kind.strip().lower(), kind.strip().lower())

    cap = max(1, min(int(limit), 100))
    fetch_cap = cap * 4 if ccaa else cap

    try:
        rows: list[sqlite3.Row] = []
        fts_query = _safe_fts_query(clean_q)
        if fts_query:
            sql = """
                SELECT entity_kind, entity_id, title, subtitle,
                       snippet(investigation_fts, 4, '', '', '…', 18) AS snippet
                FROM investigation_fts
                WHERE investigation_fts MATCH ?
            """
            params: list[Any] = [fts_query]
            if norm_kind:
                sql += " AND entity_kind = ?"
                params.append(norm_kind)
            sql += " ORDER BY bm25(investigation_fts) LIMIT ?"
            params.append(fetch_cap)
            try:
                rows = con.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                rows = []

        if not rows:
            like_pat = f"%{clean_q}%"
            sql = """
                SELECT entity_kind, entity_id, title, subtitle,
                       substr(body, 1, 200) AS snippet
                FROM investigation_fts
                WHERE (title LIKE ? OR subtitle LIKE ? OR body LIKE ? OR entity_id LIKE ?)
            """
            params = [like_pat, like_pat, like_pat, like_pat]
            if norm_kind:
                sql += " AND entity_kind = ?"
                params.append(norm_kind)
            sql += " LIMIT ?"
            params.append(fetch_cap)
            rows = con.execute(sql, params).fetchall()

        items: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for r in rows:
            key = (r["entity_kind"], r["entity_id"])
            if key in seen:
                continue
            if ccaa and not _item_matches_ccaa(con, r["entity_kind"], r["entity_id"], ccaa.strip()):
                continue
            seen.add(key)
            items.append(
                {
                    "entity_kind": r["entity_kind"],
                    "entity_id": r["entity_id"],
                    "title": r["title"],
                    "subtitle": r["subtitle"],
                    "snippet": r["snippet"] or "",
                }
            )
            if len(items) >= cap:
                break

        return {"items": items, "total": len(items)}
    finally:
        con.close()


def list_contracts(
    q: str | None = None,
    ccaa: str | None = None,
    scope: str | None = None,
    organism_id: str | None = None,
    company_id: str | None = None,
    minor_only: bool = False,
    year: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if q and q.strip():
            pat = f"%{q.strip()}%"
            where.append(
                "(c.title LIKE ? OR COALESCE(c.expediente, '') LIKE ? "
                "OR COALESCE(c.winner_name_raw, '') LIKE ? OR COALESCE(o.name, '') LIKE ?)"
            )
            params.extend([pat, pat, pat, pat])
        if ccaa and ccaa.strip():
            where.append("COALESCE(c.ccaa_code, t.ccaa_code) = ?")
            params.append(ccaa.strip())
        if scope and scope.strip():
            where.append("c.source_scope = ?")
            params.append(scope.strip().lower())
        if organism_id and organism_id.strip():
            where.append("c.organism_id = ?")
            params.append(organism_id.strip())
        if company_id and company_id.strip():
            where.append("c.winner_company_id = ?")
            params.append(company_id.strip())
        if minor_only:
            where.append("(c.is_minor_contract = 1 OR lower(COALESCE(c.procedure_type, '')) = 'menor')")
        if year is not None:
            where.append("substr(COALESCE(c.awarded_at, c.published_at, ''), 1, 4) = ?")
            params.append(f"{int(year):04d}")

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"""
                SELECT count(*)
                FROM contracts c
                LEFT JOIN public_organisms o ON o.id = c.organism_id
                LEFT JOIN territories t ON t.id = c.territory_id
                WHERE {where_sql}
                """,
                params,
            ).fetchone()[0]
        )

        rows = con.execute(
            f"""
            SELECT c.*, o.name AS organism_name, comp.name AS winner_company_name,
                   comp.nif AS winner_company_nif,
                   (SELECT count(*) FROM tender_documents td WHERE td.contract_id = c.id) AS documents_count
            FROM contracts c
            LEFT JOIN public_organisms o ON o.id = c.organism_id
            LEFT JOIN companies comp ON comp.id = c.winner_company_id
            LEFT JOIN territories t ON t.id = c.territory_id
            WHERE {where_sql}
            ORDER BY COALESCE(c.awarded_at, c.published_at, c.extracted_at) DESC, c.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()

        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def get_contract_detail(contract_id: str) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        raise NotFound(f"Contract {contract_id!r} not found")
    try:
        row = con.execute("SELECT * FROM contracts WHERE id = ?", (contract_id,)).fetchone()
        if row is None:
            raise NotFound(f"Contract {contract_id!r} not found")
        contract = dict(row)

        org_row = con.execute(
            "SELECT * FROM public_organisms WHERE id = ?", (contract["organism_id"],)
        ).fetchone()
        winner_comp = None
        if contract.get("winner_company_id"):
            r = con.execute(
                "SELECT * FROM companies WHERE id = ?", (contract["winner_company_id"],)
            ).fetchone()
            winner_comp = dict(r) if r else None

        winner_person = None
        if contract.get("winner_person_id"):
            r = con.execute(
                "SELECT * FROM people WHERE id = ?", (contract["winner_person_id"],)
            ).fetchone()
            winner_person = dict(r) if r else None

        docs = []
        for d in con.execute(
            "SELECT * FROM tender_documents WHERE contract_id = ? ORDER BY doc_type, id",
            (contract_id,),
        ).fetchall():
            item = dict(d)
            item["clauses"] = _parse_json(item.get("clauses_json"), {})
            docs.append(item)

        return {
            "contract": contract,
            "organism": dict(org_row) if org_row else None,
            "winner_company": winner_comp,
            "winner_person": winner_person,
            "documents": docs,
        }
    finally:
        con.close()


def list_subsidies(
    q: str | None = None,
    ccaa: str | None = None,
    scope: str | None = None,
    organism_id: str | None = None,
    company_id: str | None = None,
    masked_only: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if q and q.strip():
            pat = f"%{q.strip()}%"
            where.append(
                "(s.title LIKE ? OR COALESCE(s.bdns_convocatoria_id, '') LIKE ? "
                "OR COALESCE(s.beneficiary_name_raw, '') LIKE ? OR COALESCE(o.name, '') LIKE ?)"
            )
            params.extend([pat, pat, pat, pat])
        if ccaa and ccaa.strip():
            where.append("COALESCE(s.ccaa_code, t.ccaa_code) = ?")
            params.append(ccaa.strip())
        if scope and scope.strip():
            where.append("s.source_scope = ?")
            params.append(scope.strip().lower())
        if organism_id and organism_id.strip():
            where.append("s.organism_id = ?")
            params.append(organism_id.strip())
        if company_id and company_id.strip():
            where.append("s.beneficiary_company_id = ?")
            params.append(company_id.strip())
        if masked_only:
            where.append("s.is_masked_beneficiary = 1")

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"""
                SELECT count(*)
                FROM subsidies s
                LEFT JOIN public_organisms o ON o.id = s.organism_id
                LEFT JOIN territories t ON t.id = s.territory_id
                WHERE {where_sql}
                """,
                params,
            ).fetchone()[0]
        )

        rows = con.execute(
            f"""
            SELECT s.*, o.name AS organism_name, comp.name AS beneficiary_company_name,
                   comp.nif AS beneficiary_company_nif
            FROM subsidies s
            LEFT JOIN public_organisms o ON o.id = s.organism_id
            LEFT JOIN companies comp ON comp.id = s.beneficiary_company_id
            LEFT JOIN territories t ON t.id = s.territory_id
            WHERE {where_sql}
            ORDER BY COALESCE(s.granted_at, s.registered_at, s.extracted_at) DESC, s.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()

        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def list_boe_events(
    q: str | None = None,
    gazette: str | None = None,
    event_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if q and q.strip():
            pat = f"%{q.strip()}%"
            where.append(
                "(b.title LIKE ? OR COALESCE(b.boe_id, '') LIKE ? "
                "OR COALESCE(b.department_name, '') LIKE ? OR COALESCE(b.summary_text, '') LIKE ?)"
            )
            params.extend([pat, pat, pat, pat])
        if gazette and gazette.strip():
            where.append("upper(b.gazette) = upper(?)")
            params.append(gazette.strip())
        if event_type and event_type.strip():
            where.append("lower(b.event_type) = lower(?)")
            params.append(event_type.strip())

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"SELECT count(*) FROM boe_events b WHERE {where_sql}", params
            ).fetchone()[0]
        )
        rows = con.execute(
            f"""
            SELECT b.*, o.name AS organism_name
            FROM boe_events b
            LEFT JOIN public_organisms o ON o.id = b.organism_id
            WHERE {where_sql}
            ORDER BY b.published_at DESC, b.id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def list_companies(
    q: str | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if q and q.strip():
            pat = f"%{q.strip()}%"
            where.append(
                "(c.name LIKE ? OR COALESCE(c.nif, '') LIKE ? OR COALESCE(c.domicilio, '') LIKE ?)"
            )
            params.extend([pat, pat, pat])
        if status and status.strip():
            where.append("lower(c.status) = lower(?)")
            params.append(status.strip())

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"SELECT count(*) FROM companies c WHERE {where_sql}", params
            ).fetchone()[0]
        )
        rows = con.execute(
            f"""
            SELECT c.*,
                   (SELECT count(*) FROM contracts ctr WHERE ctr.winner_company_id = c.id) AS contracts_count,
                   (SELECT count(*) FROM subsidies sub WHERE sub.beneficiary_company_id = c.id) AS subsidies_count,
                   (SELECT count(*) FROM company_roles cr WHERE cr.company_id = c.id) AS roles_count
            FROM companies c
            WHERE {where_sql}
            ORDER BY (contracts_count + subsidies_count) DESC, c.name ASC
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def list_organisms(
    q: str | None = None,
    ccaa: str | None = None,
    admin_level: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if q and q.strip():
            pat = f"%{q.strip()}%"
            where.append(
                "(o.name LIKE ? OR COALESCE(o.dir3_code, '') LIKE ? OR COALESCE(o.nif, '') LIKE ?)"
            )
            params.extend([pat, pat, pat])
        if ccaa and ccaa.strip():
            where.append("COALESCE(o.ccaa_code, t.ccaa_code) = ?")
            params.append(ccaa.strip())
        if admin_level and admin_level.strip():
            where.append("lower(o.admin_level) = lower(?)")
            params.append(admin_level.strip())

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"""
                SELECT count(*)
                FROM public_organisms o
                LEFT JOIN territories t ON t.id = o.territory_id
                WHERE {where_sql}
                """,
                params,
            ).fetchone()[0]
        )
        rows = con.execute(
            f"""
            SELECT o.*, t.name AS territory_name,
                   (SELECT count(*) FROM contracts c WHERE c.organism_id = o.id) AS contracts_count,
                   (SELECT count(*) FROM subsidies s WHERE s.organism_id = o.id) AS subsidies_count
            FROM public_organisms o
            LEFT JOIN territories t ON t.id = o.territory_id
            WHERE {where_sql}
            ORDER BY (contracts_count + subsidies_count) DESC, o.name ASC
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def list_electoral(
    q: str | None = None,
    election_type: str | None = None,
    year: int | None = None,
    territory_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if q and q.strip():
            pat = f"%{q.strip()}%"
            where.append(
                "(ec.candidate_name_raw LIKE ? OR ec.party_name LIKE ? OR COALESCE(ec.constituency_name, '') LIKE ?)"
            )
            params.extend([pat, pat, pat])
        if election_type and election_type.strip():
            where.append("lower(ec.election_type) = lower(?)")
            params.append(election_type.strip())
        if year is not None:
            where.append("ec.year = ?")
            params.append(int(year))
        if territory_id and territory_id.strip():
            where.append("ec.territory_id = ?")
            params.append(territory_id.strip())

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"SELECT count(*) FROM electoral_candidacies ec WHERE {where_sql}", params
            ).fetchone()[0]
        )
        rows = con.execute(
            f"""
            SELECT ec.*, p.full_name AS person_name, t.name AS territory_name
            FROM electoral_candidacies ec
            LEFT JOIN people p ON p.id = ec.person_id
            LEFT JOIN territories t ON t.id = ec.territory_id
            WHERE {where_sql}
            ORDER BY ec.year DESC, ec.election_date DESC, COALESCE(ec.position_order, 9999) ASC, ec.id
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def list_officials(
    q: str | None = None,
    category: str | None = None,
    active_only: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if q and q.strip():
            pat = f"%{q.strip()}%"
            where.append(
                "(po.full_name_raw LIKE ? OR po.role_title LIKE ? OR COALESCE(o.name, '') LIKE ?)"
            )
            params.extend([pat, pat, pat])
        if category and category.strip():
            where.append("lower(po.role_category) = lower(?)")
            params.append(category.strip())
        if active_only:
            where.append("po.is_active = 1")

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"""
                SELECT count(*)
                FROM public_officials po
                LEFT JOIN public_organisms o ON o.id = po.organism_id
                WHERE {where_sql}
                """,
                params,
            ).fetchone()[0]
        )
        rows = con.execute(
            f"""
            SELECT po.*, o.name AS organism_name, t.name AS territory_name, p.full_name AS person_name
            FROM public_officials po
            LEFT JOIN public_organisms o ON o.id = po.organism_id
            LEFT JOIN territories t ON t.id = po.territory_id
            LEFT JOIN people p ON p.id = po.person_id
            WHERE {where_sql}
            ORDER BY COALESCE(po.start_date, '') DESC, po.full_name_raw ASC
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def _hydrate_link_peer(con: sqlite3.Connection, peer_type: str, peer_id: str) -> str:
    node = weak_links._hydrate_node(con, peer_type, peer_id)
    if node and node.get("label"):
        return str(node["label"])
    return peer_id


def _load_entity_links_for_node(
    con: sqlite3.Connection,
    node_type: str,
    node_id: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = con.execute(
        """
        SELECT *
        FROM entity_links
        WHERE (src_type = ? AND src_id = ?) OR (dst_type = ? AND dst_id = ?)
        ORDER BY CASE WHEN link_kind = 'inferred_weak' THEN 0 ELSE 1 END, confidence DESC, id
        LIMIT 250
        """,
        (node_type, node_id, node_type, node_id),
    ).fetchall()

    direct_links: list[dict[str, Any]] = []
    inferred_weak_links: list[dict[str, Any]] = []
    peer_cache: dict[tuple[str, str], str] = {
        (node_type, node_id): _hydrate_link_peer(con, node_type, node_id)
    }

    for r in rows:
        item = dict(r)
        item["path"] = _parse_json(item.pop("path_json", None), [])
        item["evidence"] = _parse_json(item.pop("evidence_json", None), {})
        src_key = (item["src_type"], item["src_id"])
        dst_key = (item["dst_type"], item["dst_id"])
        if src_key not in peer_cache:
            peer_cache[src_key] = _hydrate_link_peer(con, *src_key)
        if dst_key not in peer_cache:
            peer_cache[dst_key] = _hydrate_link_peer(con, *dst_key)
        item["src_label"] = peer_cache[src_key]
        item["dst_label"] = peer_cache[dst_key]

        if item["src_type"] == node_type and item["src_id"] == node_id:
            peer_type, peer_id = item["dst_type"], item["dst_id"]
            direction = "outgoing"
        else:
            peer_type, peer_id = item["src_type"], item["src_id"]
            direction = "incoming"
        item["direction"] = direction
        item["peer_type"] = peer_type
        item["peer_id"] = peer_id
        item["peer_label"] = peer_cache[(peer_type, peer_id)]

        if item["link_kind"] == "inferred_weak":
            inferred_weak_links.append(item)
        else:
            direct_links.append(item)

    return direct_links, inferred_weak_links


def _load_alerts_for_records(
    con: sqlite3.Connection,
    pairs: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    if not pairs:
        return []
    clauses: list[str] = []
    params: list[str] = []
    for tbl, rid in pairs[:80]:
        if tbl in VALID_RECORD_TABLES:
            clauses.append("(ev.record_table = ? AND ev.record_id = ?)")
            params.extend([tbl, rid])
    if not clauses:
        return []
    rows = con.execute(
        f"""
        SELECT DISTINCT a.*
        FROM investigation_alerts a
        JOIN alert_evidence_records ev ON ev.alert_id = a.id
        WHERE {" OR ".join(clauses)}
        ORDER BY
            CASE a.severity
                WHEN 'critical' THEN 4
                WHEN 'high' THEN 3
                WHEN 'medium' THEN 2
                ELSE 1
            END DESC,
            a.confidence DESC,
            a.created_at DESC
        LIMIT 50
        """,
        params,
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["metrics"] = _parse_json(item.get("metrics_json"), {})
        out.append(item)
    return out


def _territory_scope_filter(
    terr: dict[str, Any],
    table_alias: str,
    terr_alias: str = "t",
    *,
    has_ccaa_col: bool = False,
    has_prov_col: bool = False,
) -> tuple[str, list[Any]]:
    level = terr.get("level")
    tid = terr["id"]
    if level == "country":
        return "1=1", []
    if level == "autonomous_community" and terr.get("ccaa_code"):
        ccaa_code = terr["ccaa_code"]
        if has_ccaa_col:
            return f"({table_alias}.territory_id = ? OR COALESCE({table_alias}.ccaa_code, {terr_alias}.ccaa_code) = ?)", [tid, ccaa_code]
        return f"({table_alias}.territory_id = ? OR {terr_alias}.ccaa_code = ?)", [tid, ccaa_code]
    if level == "province" and terr.get("province_code"):
        prov_code = terr["province_code"]
        if has_prov_col:
            return f"({table_alias}.territory_id = ? OR COALESCE({table_alias}.province_code, {terr_alias}.province_code) = ?)", [tid, prov_code]
        return f"({table_alias}.territory_id = ? OR {terr_alias}.province_code = ?)", [tid, prov_code]
    return f"({table_alias}.territory_id = ? OR {terr_alias}.parent_id = ?)", [tid, tid]


def get_entity_dossier(kind: str, entity_id: str) -> dict[str, Any]:
    norm_kind = _normalize_dossier_kind(kind)
    con = _open_ro()
    if con is None:
        raise NotFound(f"{norm_kind} {entity_id!r} not found")

    try:
        table_map = {
            "organism": "public_organisms",
            "company": "companies",
            "person": "people",
            "territory": "territories",
            "contract": "contracts",
            "subsidy": "subsidies",
            "boe_event": "boe_events",
            "electoral_candidacy": "electoral_candidacies",
            "public_official": "public_officials",
        }
        row = con.execute(
            f"SELECT * FROM {table_map[norm_kind]} WHERE id = ?",
            (entity_id,),
        ).fetchone()
        if row is None:
            raise NotFound(f"{norm_kind} {entity_id!r} not found")
        entity = dict(row)

        aliases: list[dict[str, Any]] = []
        if norm_kind in ("organism", "company", "person"):
            aliases = [
                dict(a)
                for a in con.execute(
                    "SELECT * FROM entity_aliases WHERE entity_kind = ? AND entity_id = ? ORDER BY confidence DESC",
                    (norm_kind, entity_id),
                ).fetchall()
            ]

        direct_links, inferred_weak_links = _load_entity_links_for_node(con, norm_kind, entity_id)

        contracts: list[dict[str, Any]] = []
        subsidies: list[dict[str, Any]] = []
        company_roles: list[dict[str, Any]] = []
        electoral_candidacies: list[dict[str, Any]] = []
        public_officials: list[dict[str, Any]] = []
        boe_events: list[dict[str, Any]] = []
        documents: list[dict[str, Any]] = []
        evidence_pairs: list[tuple[str, str]] = [(table_map[norm_kind], entity_id)]

        if norm_kind == "organism":
            contracts = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT c.*, comp.name AS winner_company_name
                    FROM contracts c
                    LEFT JOIN companies comp ON comp.id = c.winner_company_id
                    WHERE c.organism_id = ?
                    ORDER BY COALESCE(c.awarded_at, c.published_at) DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            subsidies = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT s.*, comp.name AS beneficiary_company_name
                    FROM subsidies s
                    LEFT JOIN companies comp ON comp.id = s.beneficiary_company_id
                    WHERE s.organism_id = ?
                    ORDER BY COALESCE(s.granted_at, s.registered_at) DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            public_officials = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT po.*, p.full_name AS person_name
                    FROM public_officials po
                    LEFT JOIN people p ON p.id = po.person_id
                    WHERE po.organism_id = ?
                    ORDER BY COALESCE(po.start_date, '') DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            boe_events = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM boe_events WHERE organism_id = ? ORDER BY published_at DESC LIMIT 100",
                    (entity_id,),
                ).fetchall()
            ]
            evidence_pairs.extend([("contracts", c["id"]) for c in contracts[:20]])
            evidence_pairs.extend([("subsidies", s["id"]) for s in subsidies[:20]])

        elif norm_kind == "company":
            contracts = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT c.*, o.name AS organism_name
                    FROM contracts c
                    LEFT JOIN public_organisms o ON o.id = c.organism_id
                    WHERE c.winner_company_id = ?
                    ORDER BY COALESCE(c.awarded_at, c.published_at) DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            subsidies = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT s.*, o.name AS organism_name
                    FROM subsidies s
                    LEFT JOIN public_organisms o ON o.id = s.organism_id
                    WHERE s.beneficiary_company_id = ?
                    ORDER BY COALESCE(s.granted_at, s.registered_at) DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            company_roles = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT cr.*, p.full_name, COALESCE(p.full_name, p.id) AS person_name,
                           p.is_deanonymized, p.borme_persona_hash
                    FROM company_roles cr
                    LEFT JOIN people p ON p.id = cr.person_id
                    WHERE cr.company_id = ?
                    ORDER BY COALESCE(cr.borme_date, '') DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            boe_events = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT DISTINCT be.*
                    FROM boe_events be
                    LEFT JOIN company_roles cr ON cr.boe_event_id = be.id
                    WHERE cr.company_id = ? OR be.id = ?
                    ORDER BY be.published_at DESC
                    LIMIT 100
                    """,
                    (entity_id, entity.get("raw_ref") or ""),
                ).fetchall()
            ]
            evidence_pairs.extend([("contracts", c["id"]) for c in contracts[:20]])
            evidence_pairs.extend([("subsidies", s["id"]) for s in subsidies[:20]])

        elif norm_kind == "person":
            contracts = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT c.*, o.name AS organism_name
                    FROM contracts c
                    LEFT JOIN public_organisms o ON o.id = c.organism_id
                    WHERE c.winner_person_id = ?
                    ORDER BY COALESCE(c.awarded_at, c.published_at) DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            subsidies = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT s.*, o.name AS organism_name
                    FROM subsidies s
                    LEFT JOIN public_organisms o ON o.id = s.organism_id
                    WHERE s.beneficiary_person_id = ?
                    ORDER BY COALESCE(s.granted_at, s.registered_at) DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            company_roles = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT cr.*, c.name AS company_name, c.nif AS company_nif, c.status AS company_status
                    FROM company_roles cr
                    LEFT JOIN companies c ON c.id = cr.company_id
                    WHERE cr.person_id = ?
                    ORDER BY COALESCE(cr.borme_date, '') DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            electoral_candidacies = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT ec.*, t.name AS territory_name
                    FROM electoral_candidacies ec
                    LEFT JOIN territories t ON t.id = ec.territory_id
                    WHERE ec.person_id = ?
                    ORDER BY ec.year DESC, ec.election_date DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            public_officials = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT po.*, o.name AS organism_name, t.name AS territory_name
                    FROM public_officials po
                    LEFT JOIN public_organisms o ON o.id = po.organism_id
                    LEFT JOIN territories t ON t.id = po.territory_id
                    WHERE po.person_id = ?
                    ORDER BY COALESCE(po.start_date, '') DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            boe_events = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT DISTINCT be.*
                    FROM boe_events be
                    WHERE be.id IN (
                        SELECT boe_event_id FROM company_roles WHERE person_id = ? AND boe_event_id IS NOT NULL
                        UNION
                        SELECT boe_event_id FROM electoral_candidacies WHERE person_id = ? AND boe_event_id IS NOT NULL
                        UNION
                        SELECT boe_event_id FROM public_officials WHERE person_id = ? AND boe_event_id IS NOT NULL
                    )
                    ORDER BY be.published_at DESC
                    LIMIT 100
                    """,
                    (entity_id, entity_id, entity_id),
                ).fetchall()
            ]
            evidence_pairs.extend([("company_roles", r["id"]) for r in company_roles[:20]])
            evidence_pairs.extend([("electoral_candidacies", e["id"]) for e in electoral_candidacies[:20]])
            evidence_pairs.extend([("public_officials", o["id"]) for o in public_officials[:20]])

        elif norm_kind == "territory":
            c_cond, c_params = _territory_scope_filter(entity, "c", "t", has_ccaa_col=True)
            contracts = [
                dict(r)
                for r in con.execute(
                    f"""
                    SELECT c.*, o.name AS organism_name, comp.name AS winner_company_name
                    FROM contracts c
                    LEFT JOIN territories t ON t.id = c.territory_id
                    LEFT JOIN public_organisms o ON o.id = c.organism_id
                    LEFT JOIN companies comp ON comp.id = c.winner_company_id
                    WHERE {c_cond}
                    ORDER BY COALESCE(c.awarded_at, c.published_at) DESC
                    LIMIT 100
                    """,
                    c_params,
                ).fetchall()
            ]
            s_cond, s_params = _territory_scope_filter(entity, "s", "t", has_ccaa_col=True)
            subsidies = [
                dict(r)
                for r in con.execute(
                    f"""
                    SELECT s.*, o.name AS organism_name, comp.name AS beneficiary_company_name
                    FROM subsidies s
                    LEFT JOIN territories t ON t.id = s.territory_id
                    LEFT JOIN public_organisms o ON o.id = s.organism_id
                    LEFT JOIN companies comp ON comp.id = s.beneficiary_company_id
                    WHERE {s_cond}
                    ORDER BY COALESCE(s.granted_at, s.registered_at) DESC
                    LIMIT 100
                    """,
                    s_params,
                ).fetchall()
            ]
            e_cond, e_params = _territory_scope_filter(entity, "ec", "t")
            electoral_candidacies = [
                dict(r)
                for r in con.execute(
                    f"""
                    SELECT ec.*, p.full_name AS person_name
                    FROM electoral_candidacies ec
                    LEFT JOIN territories t ON t.id = ec.territory_id
                    LEFT JOIN people p ON p.id = ec.person_id
                    WHERE {e_cond}
                    ORDER BY ec.year DESC, COALESCE(ec.position_order, 9999) ASC
                    LIMIT 100
                    """,
                    e_params,
                ).fetchall()
            ]
            o_cond, o_params = _territory_scope_filter(entity, "po", "t")
            public_officials = [
                dict(r)
                for r in con.execute(
                    f"""
                    SELECT po.*, o.name AS organism_name
                    FROM public_officials po
                    LEFT JOIN territories t ON t.id = po.territory_id
                    LEFT JOIN public_organisms o ON o.id = po.organism_id
                    WHERE {o_cond}
                    ORDER BY COALESCE(po.start_date, '') DESC
                    LIMIT 100
                    """,
                    o_params,
                ).fetchall()
            ]
            b_cond, b_params = _territory_scope_filter(entity, "be", "t")
            boe_events = [
                dict(r)
                for r in con.execute(
                    f"""
                    SELECT be.*
                    FROM boe_events be
                    LEFT JOIN territories t ON t.id = be.territory_id
                    WHERE {b_cond}
                    ORDER BY be.published_at DESC
                    LIMIT 100
                    """,
                    b_params,
                ).fetchall()
            ]
            evidence_pairs.extend([("contracts", c["id"]) for c in contracts[:20]])
            evidence_pairs.extend([("subsidies", s["id"]) for s in subsidies[:20]])

        elif norm_kind == "contract":
            contracts = [entity]
            for d in con.execute(
                "SELECT * FROM tender_documents WHERE contract_id = ? ORDER BY doc_type, id",
                (entity_id,),
            ).fetchall():
                item = dict(d)
                item["clauses"] = _parse_json(item.get("clauses_json"), {})
                documents.append(item)
                evidence_pairs.append(("tender_documents", item["id"]))
            if entity.get("organism_id"):
                evidence_pairs.append(("public_organisms", entity["organism_id"]))
            if entity.get("winner_company_id"):
                evidence_pairs.append(("companies", entity["winner_company_id"]))
                company_roles = [
                    dict(r)
                    for r in con.execute(
                        """
                        SELECT cr.*, c.name AS company_name, COALESCE(p.full_name, p.id) AS person_name
                        FROM company_roles cr
                        LEFT JOIN companies c ON c.id = cr.company_id
                        LEFT JOIN people p ON p.id = cr.person_id
                        WHERE cr.company_id = ?
                        ORDER BY COALESCE(cr.borme_date, '') DESC
                        LIMIT 100
                        """,
                        (entity["winner_company_id"],),
                    ).fetchall()
                ]
            if entity.get("winner_person_id"):
                evidence_pairs.append(("people", entity["winner_person_id"]))

        elif norm_kind == "subsidy":
            subsidies = [entity]
            if entity.get("organism_id"):
                evidence_pairs.append(("public_organisms", entity["organism_id"]))
            if entity.get("beneficiary_company_id"):
                evidence_pairs.append(("companies", entity["beneficiary_company_id"]))
                company_roles = [
                    dict(r)
                    for r in con.execute(
                        """
                        SELECT cr.*, c.name AS company_name, COALESCE(p.full_name, p.id) AS person_name
                        FROM company_roles cr
                        LEFT JOIN companies c ON c.id = cr.company_id
                        LEFT JOIN people p ON p.id = cr.person_id
                        WHERE cr.company_id = ?
                        ORDER BY COALESCE(cr.borme_date, '') DESC
                        LIMIT 100
                        """,
                        (entity["beneficiary_company_id"],),
                    ).fetchall()
                ]
            if entity.get("beneficiary_person_id"):
                evidence_pairs.append(("people", entity["beneficiary_person_id"]))

        elif norm_kind == "boe_event":
            boe_events = [entity]
            company_roles = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT cr.*, c.name AS company_name, COALESCE(p.full_name, p.id) AS person_name
                    FROM company_roles cr
                    LEFT JOIN companies c ON c.id = cr.company_id
                    LEFT JOIN people p ON p.id = cr.person_id
                    WHERE cr.boe_event_id = ?
                    ORDER BY COALESCE(cr.borme_date, '') DESC
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            electoral_candidacies = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT ec.*, p.full_name AS person_name
                    FROM electoral_candidacies ec
                    LEFT JOIN people p ON p.id = ec.person_id
                    WHERE ec.boe_event_id = ?
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            public_officials = [
                dict(r)
                for r in con.execute(
                    """
                    SELECT po.*, o.name AS organism_name
                    FROM public_officials po
                    LEFT JOIN public_organisms o ON o.id = po.organism_id
                    WHERE po.boe_event_id = ?
                    LIMIT 100
                    """,
                    (entity_id,),
                ).fetchall()
            ]
            if entity.get("organism_id"):
                evidence_pairs.append(("public_organisms", entity["organism_id"]))

        elif norm_kind == "electoral_candidacy":
            electoral_candidacies = [entity]
            pid = entity.get("person_id")
            if pid:
                evidence_pairs.append(("people", pid))
                company_roles = [
                    dict(r)
                    for r in con.execute(
                        """
                        SELECT cr.*, c.name AS company_name, COALESCE(p.full_name, p.id) AS person_name
                        FROM company_roles cr
                        LEFT JOIN companies c ON c.id = cr.company_id
                        LEFT JOIN people p ON p.id = cr.person_id
                        WHERE cr.person_id = ?
                        ORDER BY COALESCE(cr.borme_date, '') DESC
                        LIMIT 100
                        """,
                        (pid,),
                    ).fetchall()
                ]
                public_officials = [
                    dict(r)
                    for r in con.execute(
                        """
                        SELECT po.*, o.name AS organism_name
                        FROM public_officials po
                        LEFT JOIN public_organisms o ON o.id = po.organism_id
                        WHERE po.person_id = ?
                        LIMIT 100
                        """,
                        (pid,),
                    ).fetchall()
                ]
            if entity.get("boe_event_id"):
                boe_events = [
                    dict(r)
                    for r in con.execute(
                        "SELECT * FROM boe_events WHERE id = ?",
                        (entity["boe_event_id"],),
                    ).fetchall()
                ]

        elif norm_kind == "public_official":
            public_officials = [entity]
            pid = entity.get("person_id")
            if pid:
                evidence_pairs.append(("people", pid))
                company_roles = [
                    dict(r)
                    for r in con.execute(
                        """
                        SELECT cr.*, c.name AS company_name, COALESCE(p.full_name, p.id) AS person_name
                        FROM company_roles cr
                        LEFT JOIN companies c ON c.id = cr.company_id
                        LEFT JOIN people p ON p.id = cr.person_id
                        WHERE cr.person_id = ?
                        ORDER BY COALESCE(cr.borme_date, '') DESC
                        LIMIT 100
                        """,
                        (pid,),
                    ).fetchall()
                ]
                electoral_candidacies = [
                    dict(r)
                    for r in con.execute(
                        """
                        SELECT ec.*, t.name AS territory_name
                        FROM electoral_candidacies ec
                        LEFT JOIN territories t ON t.id = ec.territory_id
                        WHERE ec.person_id = ?
                        ORDER BY ec.year DESC
                        LIMIT 100
                        """,
                        (pid,),
                    ).fetchall()
                ]
            if entity.get("organism_id"):
                evidence_pairs.append(("public_organisms", entity["organism_id"]))
            if entity.get("boe_event_id"):
                boe_events = [
                    dict(r)
                    for r in con.execute(
                        "SELECT * FROM boe_events WHERE id = ?",
                        (entity["boe_event_id"],),
                    ).fetchall()
                ]

        alerts = _load_alerts_for_records(con, evidence_pairs)

        return {
            "kind": norm_kind,
            "id": entity_id,
            "entity": entity,
            "aliases": aliases,
            "direct_links": direct_links,
            "inferred_weak_links": inferred_weak_links,
            "contracts": contracts,
            "documents": documents,
            "subsidies": subsidies,
            "company_roles": company_roles,
            "electoral_candidacies": electoral_candidacies,
            "public_officials": public_officials,
            "boe_events": boe_events,
            "alerts": alerts,
        }
    finally:
        con.close()


def get_territory_summary(territory_id: str) -> dict[str, Any]:
    empty = {
        "found": False,
        "territory_id": territory_id,
        "counts": {
            "organisms": 0,
            "contracts": 0,
            "subsidies": 0,
            "companies": 0,
            "electoral_candidacies": 0,
            "public_officials": 0,
            "alerts": 0,
        },
    }
    con = _open_ro()
    if con is None:
        return empty
    try:
        trow = con.execute("SELECT * FROM territories WHERE id = ?", (territory_id,)).fetchone()
        if trow is None:
            return empty
        terr = dict(trow)

        o_cond, o_params = _territory_scope_filter(terr, "o", "t", has_ccaa_col=True, has_prov_col=True)
        org_cnt = int(
            con.execute(
                f"SELECT count(*) FROM public_organisms o LEFT JOIN territories t ON t.id = o.territory_id WHERE {o_cond}",
                o_params,
            ).fetchone()[0]
        )

        c_cond, c_params = _territory_scope_filter(terr, "c", "t", has_ccaa_col=True)
        ctr_cnt = int(
            con.execute(
                f"SELECT count(*) FROM contracts c LEFT JOIN territories t ON t.id = c.territory_id WHERE {c_cond}",
                c_params,
            ).fetchone()[0]
        )

        s_cond, s_params = _territory_scope_filter(terr, "s", "t", has_ccaa_col=True)
        sub_cnt = int(
            con.execute(
                f"SELECT count(*) FROM subsidies s LEFT JOIN territories t ON t.id = s.territory_id WHERE {s_cond}",
                s_params,
            ).fetchone()[0]
        )

        comp_cond, comp_params = _territory_scope_filter(terr, "comp", "t", has_prov_col=True)
        comp_cnt = int(
            con.execute(
                f"SELECT count(*) FROM companies comp LEFT JOIN territories t ON t.id = comp.territory_id WHERE {comp_cond}",
                comp_params,
            ).fetchone()[0]
        )

        ec_cond, ec_params = _territory_scope_filter(terr, "ec", "t")
        ec_cnt = int(
            con.execute(
                f"SELECT count(*) FROM electoral_candidacies ec LEFT JOIN territories t ON t.id = ec.territory_id WHERE {ec_cond}",
                ec_params,
            ).fetchone()[0]
        )

        po_cond, po_params = _territory_scope_filter(terr, "po", "t")
        po_cnt = int(
            con.execute(
                f"SELECT count(*) FROM public_officials po LEFT JOIN territories t ON t.id = po.territory_id WHERE {po_cond}",
                po_params,
            ).fetchone()[0]
        )

        alert_cnt = int(
            con.execute(
                f"""
                SELECT count(DISTINCT ev.alert_id)
                FROM alert_evidence_records ev
                LEFT JOIN contracts c ON ev.record_table = 'contracts' AND c.id = ev.record_id
                LEFT JOIN territories tc ON tc.id = c.territory_id
                LEFT JOIN subsidies s ON ev.record_table = 'subsidies' AND s.id = ev.record_id
                LEFT JOIN territories ts ON ts.id = s.territory_id
                LEFT JOIN public_organisms o ON ev.record_table = 'public_organisms' AND o.id = ev.record_id
                LEFT JOIN territories to_ ON to_.id = o.territory_id
                WHERE (ev.record_table = 'territories' AND ev.record_id = ?)
                   OR (c.id IS NOT NULL AND {c_cond.replace('t.', 'tc.')})
                   OR (s.id IS NOT NULL AND {s_cond.replace('t.', 'ts.')})
                   OR (o.id IS NOT NULL AND {o_cond.replace('t.', 'to_.')})
                """,
                [territory_id, *c_params, *s_params, *o_params],
            ).fetchone()[0]
        )

        counts = {
            "organisms": org_cnt,
            "contracts": ctr_cnt,
            "subsidies": sub_cnt,
            "companies": comp_cnt,
            "electoral_candidacies": ec_cnt,
            "public_officials": po_cnt,
            "alerts": alert_cnt,
        }
        return {
            "found": any(v > 0 for v in counts.values()),
            "territory_id": territory_id,
            "territory": terr,
            "counts": counts,
        }
    finally:
        con.close()


def explore_links(
    node_type: str,
    node_id: str,
    max_hops: int = 2,
    include_inferred: bool = True,
    limit: int = 100,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {
            "found": False,
            "root": {"type": node_type, "id": node_id},
            "nodes": [],
            "edges": [],
            "paths": [],
        }
    try:
        return weak_links.explore_graph(
            con,
            node_type=node_type,
            node_id=node_id,
            max_hops=max_hops,
            include_inferred=include_inferred,
            limit=limit,
        )
    finally:
        con.close()


def list_alerts(
    severity: str | None = None,
    status: str | None = None,
    pattern_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if severity and severity.strip():
            where.append("lower(a.severity) = lower(?)")
            params.append(severity.strip())
        if status and status.strip():
            where.append("lower(a.status) = lower(?)")
            params.append(status.strip())
        if pattern_type and pattern_type.strip():
            where.append("lower(a.pattern_type) = lower(?)")
            params.append(pattern_type.strip())

        where_sql = " AND ".join(where)
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        total = int(
            con.execute(
                f"SELECT count(*) FROM investigation_alerts a WHERE {where_sql}",
                params,
            ).fetchone()[0]
        )

        rows = con.execute(
            f"""
            SELECT a.*,
                   (SELECT count(*) FROM alert_evidence_records ev WHERE ev.alert_id = a.id) AS evidence_count,
                   (SELECT count(*) FROM alert_web_sources ws WHERE ws.alert_id = a.id) AS web_sources_count
            FROM investigation_alerts a
            WHERE {where_sql}
            ORDER BY
                CASE a.severity
                    WHEN 'critical' THEN 4
                    WHEN 'high' THEN 3
                    WHEN 'medium' THEN 2
                    ELSE 1
                END DESC,
                a.confidence DESC,
                a.created_at DESC
            LIMIT ? OFFSET ?
            """,
            [*params, cap, off],
        ).fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["metrics"] = _parse_json(item.get("metrics_json"), {})
            items.append(item)

        return {
            "items": items,
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def get_alert_detail(alert_id: str) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        raise NotFound(f"Alert {alert_id!r} not found")
    try:
        row = con.execute(
            "SELECT * FROM investigation_alerts WHERE id = ?", (alert_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"Alert {alert_id!r} not found")
        alert = dict(row)
        alert["metrics"] = _parse_json(alert.get("metrics_json"), {})

        script_row = con.execute(
            "SELECT * FROM agent_scripts WHERE id = ?", (alert["script_id"],)
        ).fetchone()
        script = dict(script_row) if script_row else None

        ev_rows = con.execute(
            "SELECT * FROM alert_evidence_records WHERE alert_id = ? ORDER BY id",
            (alert_id,),
        ).fetchall()
        evidence_records: list[dict[str, Any]] = []
        for ev in ev_rows:
            item = dict(ev)
            tbl = item["record_table"]
            rid = item["record_id"]
            exists_in_db = False
            if tbl in VALID_RECORD_TABLES:
                exists_in_db = (
                    con.execute(
                        f'SELECT 1 FROM "{tbl}" WHERE id = ?', (rid,)
                    ).fetchone()
                    is not None
                )
            item["exists_in_db"] = exists_in_db
            item["snapshot"] = _parse_json(item.get("snapshot_json"), {})
            evidence_records.append(item)

        web_sources = [
            dict(ws)
            for ws in con.execute(
                """
                SELECT * FROM alert_web_sources
                WHERE alert_id = ?
                ORDER BY relevance_score DESC, id
                """,
                (alert_id,),
            ).fetchall()
        ]

        return {
            "alert": alert,
            "script": script,
            "evidence_records": evidence_records,
            "web_sources": web_sources,
        }
    finally:
        con.close()


def update_alert_status(alert_id: str, status: str) -> dict[str, Any]:
    clean_status = (status or "").strip().lower()
    if clean_status not in _VALID_ALERT_STATUSES:
        raise ValueError(
            f"Invalid alert status {status!r}; expected one of {sorted(_VALID_ALERT_STATUSES)}"
        )

    db_path = get_investigation_db_path()
    if not db_path.exists():
        raise NotFound(f"Alert {alert_id!r} not found")

    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        row = con.execute(
            "SELECT * FROM investigation_alerts WHERE id = ?", (alert_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"Alert {alert_id!r} not found")
        alert = dict(row)

        with con:
            con.execute(
                "UPDATE investigation_alerts SET status = ? WHERE id = ?",
                (clean_status, alert_id),
            )
            con.execute(
                "DELETE FROM investigation_fts WHERE entity_kind = 'alert' AND entity_id = ?",
                (alert_id,),
            )
            con.execute(
                """
                INSERT INTO investigation_fts (entity_kind, entity_id, title, subtitle, body)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    "alert",
                    alert_id,
                    alert["title"],
                    f"{alert['pattern_type']} · {alert['severity']} · {clean_status}",
                    f"{alert['summary']} {alert['reasoning']} {alert.get('web_investigation_summary') or ''}".strip(),
                ),
            )

        updated = dict(
            con.execute("SELECT * FROM investigation_alerts WHERE id = ?", (alert_id,)).fetchone()
        )
        updated["metrics"] = _parse_json(updated.get("metrics_json"), {})
        return updated
    finally:
        con.close()


def trigger_agent_run(
    prompt: str | None = None,
    investigate: bool = True,
    async_run: bool = False,
    max_scripts: int = 8,
    max_alerts_to_investigate: int = 10,
) -> dict[str, Any]:
    db_path = _ensure_rw_db()
    scripts_cap = max(1, min(int(max_scripts), 20))
    alerts_cap = max(0, min(int(max_alerts_to_investigate), 50))

    if not async_run:
        return agents.run_agent_sweep(
            db_path,
            trigger="manual",
            prompt=prompt,
            investigate=investigate,
            max_scripts=scripts_cap,
            max_alerts_to_investigate=alerts_cap,
        )

    con = inv_db.connect(readonly=True, db_path=db_path)
    try:
        existing_ids = {
            r[0] for r in con.execute("SELECT id FROM agent_runs").fetchall()
        }
    finally:
        con.close()

    holder: dict[str, Any] = {}
    run_id_ready = threading.Event()

    def _worker() -> None:
        current = threading.current_thread()
        try:
            holder["result"] = agents.run_agent_sweep(
                db_path,
                trigger="manual",
                prompt=prompt,
                investigate=investigate,
                max_scripts=scripts_cap,
                max_alerts_to_investigate=alerts_cap,
            )
        except Exception as exc:
            holder["error"] = str(exc)
        finally:
            run_id_ready.set()
            with _AGENT_THREADS_LOCK:
                for k in [k for k, t in _AGENT_THREADS.items() if t is current or not t.is_alive()]:
                    _AGENT_THREADS.pop(k, None)

    thread = threading.Thread(target=_worker, name="agora-agent-run", daemon=True)
    thread.start()

    run_id: str | None = None
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if "result" in holder and isinstance(holder["result"], dict):
            run_id = holder["result"].get("run_id")
            break
        con_p = inv_db.connect(readonly=True, db_path=db_path)
        try:
            rows = con_p.execute(
                "SELECT id FROM agent_runs ORDER BY started_at DESC LIMIT 10"
            ).fetchall()
            for r in rows:
                if r["id"] not in existing_ids:
                    run_id = r["id"]
                    break
        finally:
            con_p.close()
        if run_id or not thread.is_alive():
            break
        time.sleep(0.02)

    if run_id:
        with _AGENT_THREADS_LOCK:
            for k in [k for k, t in _AGENT_THREADS.items() if not t.is_alive()]:
                _AGENT_THREADS.pop(k, None)
            if thread.is_alive():
                _AGENT_THREADS[run_id] = thread

    return {
        "run_id": run_id,
        "status": "running" if thread.is_alive() else holder.get("result", {}).get("status", "finished"),
        "async_run": True,
    }


def list_runs(limit: int = 50, offset: int = 0) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        cap = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        total = int(con.execute("SELECT count(*) FROM agent_runs").fetchone()[0])
        rows = con.execute(
            "SELECT * FROM agent_runs ORDER BY started_at DESC LIMIT ? OFFSET ?",
            (cap, off),
        ).fetchall()
        return {
            "items": [dict(r) for r in rows],
            "total": total,
            "limit": cap,
            "offset": off,
        }
    finally:
        con.close()


def get_run(run_id: str) -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        raise NotFound(f"Agent run {run_id!r} not found")
    try:
        row = con.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"Agent run {run_id!r} not found")
        scripts = [
            dict(s)
            for s in con.execute(
                "SELECT * FROM agent_scripts WHERE run_id = ? ORDER BY created_at, id",
                (run_id,),
            ).fetchall()
        ]
        alerts = []
        for a in con.execute(
            "SELECT * FROM investigation_alerts WHERE run_id = ? ORDER BY created_at DESC",
            (run_id,),
        ).fetchall():
            item = dict(a)
            item["metrics"] = _parse_json(item.get("metrics_json"), {})
            alerts.append(item)

        return {
            "run": dict(row),
            "scripts": scripts,
            "alerts": alerts,
        }
    finally:
        con.close()


def investigate_alert_online(alert_id: str, max_sources: int = 4) -> dict[str, Any]:
    db_path = get_investigation_db_path()
    if not db_path.exists():
        raise NotFound(f"Alert {alert_id!r} not found")
    con = _open_ro()
    if con is None:
        raise NotFound(f"Alert {alert_id!r} not found")
    try:
        row = con.execute(
            "SELECT 1 FROM investigation_alerts WHERE id = ?", (alert_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"Alert {alert_id!r} not found")
    finally:
        con.close()

    return web_research.investigate_alert(
        db_path,
        alert_id,
        max_sources=max(1, min(int(max_sources), 10)),
    )


def list_schedules() -> dict[str, Any]:
    con = _open_ro()
    if con is None:
        return {"items": []}
    try:
        rows = con.execute("SELECT * FROM scheduled_jobs ORDER BY id").fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["enabled"] = bool(item.get("enabled"))
            item["config"] = _parse_json(item.get("config_json"), {})
            items.append(item)
        return {"items": items}
    finally:
        con.close()


def create_schedule(
    name: str,
    job_type: str,
    interval_minutes: int,
    config: dict[str, Any] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Schedule name must not be empty")
    clean_type = (job_type or "").strip()
    if clean_type not in _VALID_JOB_TYPES:
        raise ValueError(
            f"Invalid job_type {job_type!r}; expected one of {sorted(_VALID_JOB_TYPES)}"
        )
    interval = int(interval_minutes)
    if interval < 1:
        raise ValueError("interval_minutes must be >= 1")

    db_path = _ensure_rw_db()
    sched_id = f"sched:{uuid.uuid4().hex[:10]}"
    next_run = (datetime.now(timezone.utc) + timedelta(minutes=interval)).replace(
        microsecond=0
    ).isoformat()
    config_json = json.dumps(config or {}, ensure_ascii=False)

    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        with con:
            con.execute(
                """
                INSERT INTO scheduled_jobs (
                    id, name, job_type, interval_minutes, config_json, enabled, next_run_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sched_id,
                    clean_name,
                    clean_type,
                    interval,
                    config_json,
                    1 if enabled else 0,
                    next_run,
                ),
            )
        row = dict(
            con.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (sched_id,)).fetchone()
        )
        row["enabled"] = bool(row.get("enabled"))
        row["config"] = _parse_json(row.get("config_json"), {})
        return row
    finally:
        con.close()


def update_schedule(
    schedule_id: str,
    *,
    name: str | None = None,
    interval_minutes: int | None = None,
    config: dict[str, Any] | None = None,
    enabled: bool | None = None,
    run_now: bool | None = None,
) -> dict[str, Any]:
    db_path = get_investigation_db_path()
    if not db_path.exists():
        raise NotFound(f"Schedule {schedule_id!r} not found")

    con = inv_db.connect(readonly=False, db_path=db_path)
    try:
        row = con.execute(
            "SELECT * FROM scheduled_jobs WHERE id = ?", (schedule_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"Schedule {schedule_id!r} not found")

        updates: list[str] = []
        params: list[Any] = []
        if name is not None:
            clean_name = name.strip()
            if not clean_name:
                raise ValueError("Schedule name must not be empty")
            updates.append("name = ?")
            params.append(clean_name)
        if interval_minutes is not None:
            interval = int(interval_minutes)
            if interval < 1:
                raise ValueError("interval_minutes must be >= 1")
            updates.append("interval_minutes = ?")
            params.append(interval)
        if config is not None:
            updates.append("config_json = ?")
            params.append(json.dumps(config, ensure_ascii=False))
        if enabled is not None:
            updates.append("enabled = ?")
            params.append(1 if enabled else 0)

        if updates:
            params.append(schedule_id)
            with con:
                con.execute(
                    f"UPDATE scheduled_jobs SET {', '.join(updates)} WHERE id = ?",
                    params,
                )

        current_job = dict(
            con.execute(
                "SELECT * FROM scheduled_jobs WHERE id = ?", (schedule_id,)
            ).fetchone()
        )
    finally:
        con.close()

    execution_result: dict[str, Any] | None = None
    if run_now:
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        now_iso = now_dt.isoformat()
        interval_mins = max(1, int(current_job.get("interval_minutes") or 60))
        next_iso = (now_dt + timedelta(minutes=interval_mins)).isoformat()
        try:
            outcome = scheduler.execute_scheduled_job(db_path, current_job)
            last_status = "success"
            execution_result = outcome
        except Exception as exc:
            last_status = f"failed: {type(exc).__name__}: {exc}"[:500]
            execution_result = {"status": "failed", "error": str(exc)}

        con_u = inv_db.connect(readonly=False, db_path=db_path)
        try:
            with con_u:
                con_u.execute(
                    """
                    UPDATE scheduled_jobs
                    SET last_run_at = ?,
                        next_run_at = ?,
                        last_status = ?
                    WHERE id = ?
                    """,
                    (now_iso, next_iso, last_status, schedule_id),
                )
        finally:
            con_u.close()

    con_r = inv_db.connect(readonly=True, db_path=db_path)
    try:
        updated = dict(
            con_r.execute(
                "SELECT * FROM scheduled_jobs WHERE id = ?", (schedule_id,)
            ).fetchone()
        )
        updated["enabled"] = bool(updated.get("enabled"))
        updated["config"] = _parse_json(updated.get("config_json"), {})
        if execution_result is not None:
            updated["execution_result"] = execution_result
        return updated
    finally:
        con_r.close()
