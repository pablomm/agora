"""
Deterministic weak-link discovery engine and multi-hop BFS graph explorer.

- `discover_weak_links(db_path=None)`: runs the 9 deterministic `inferred_weak`
  (`0.35 <= confidence < 0.95`, `hop_count >= 2`) rules from SPEC.md §4.2,
  verifies all endpoints exist, and materializes `path_json` + `evidence_json`
  in `entity_links`.
- `explore_graph(con, *, node_type, node_id, max_hops=2, include_inferred=True, limit=100)`:
  breadth-first graph explorer returning hydrated `nodes`, `edges` (`direct` vs
  `inferred_weak`), and `paths` with evidence.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import connect

REPO = Path(__file__).resolve().parents[3]
PIPELINES_DIR = REPO / "pipelines"
if str(PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINES_DIR))

from common.normalize import sha1_12  # noqa: E402

_NODE_TYPES = {
    "organism",
    "company",
    "person",
    "contract",
    "subsidy",
    "territory",
    "boe_event",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _link_id(
    src_type: str,
    src_id: str,
    dst_type: str,
    dst_id: str,
    relation_code: str,
) -> str:
    return f"link:{sha1_12(f'{src_type}|{src_id}|{dst_type}|{dst_id}|inferred_weak|{relation_code}')}"


def _clamp_weak_conf(val: float) -> float:
    return round(min(0.94, max(0.35, val)), 4)


def _table_exists_map(con: sqlite3.Connection) -> dict[str, set[str]]:
    tables = {
        "organism": "public_organisms",
        "company": "companies",
        "person": "people",
        "contract": "contracts",
        "subsidy": "subsidies",
        "territory": "territories",
        "boe_event": "boe_events",
    }
    out: dict[str, set[str]] = {}
    for kind, tbl in tables.items():
        out[kind] = {r[0] for r in con.execute(f"SELECT id FROM {tbl}").fetchall()}
    return out


def discover_weak_links(db_path: Path | str | None = None) -> dict[str, Any]:
    """
    Execute all 9 deterministic `inferred_weak` discovery rules and store verified
    edges in `entity_links` (`created_by = 'weak_link_engine'`).
    """
    con = connect(readonly=False, db_path=db_path)
    try:
        exists_map = _table_exists_map(con)
        now = _utc_now()
        rows_to_insert: list[tuple[Any, ...]] = []
        seen_ids: set[str] = set()
        rule_counts: dict[str, int] = defaultdict(int)

        def _emit(
            src_type: str,
            src_id: str,
            dst_type: str,
            dst_id: str,
            relation_code: str,
            confidence: float,
            hop_count: int,
            path: list[dict[str, Any]],
            evidence: dict[str, Any],
        ) -> None:
            if src_id not in exists_map.get(src_type, set()):
                return
            if dst_id not in exists_map.get(dst_type, set()):
                return
            if src_type == dst_type and src_id == dst_id:
                return
            conf = _clamp_weak_conf(confidence)
            hops = max(2, int(hop_count))
            lid = _link_id(src_type, src_id, dst_type, dst_id, relation_code)
            if lid in seen_ids:
                return
            seen_ids.add(lid)
            rows_to_insert.append(
                (
                    lid,
                    src_type,
                    src_id,
                    dst_type,
                    dst_id,
                    "inferred_weak",
                    relation_code,
                    conf,
                    hops,
                    json.dumps(path, ensure_ascii=False),
                    json.dumps(evidence, ensure_ascii=False),
                    "weak_link_engine",
                    now,
                )
            )
            rule_counts[relation_code] += 1

        # Precompute awarded companies (contracts + subsidies)
        awarded_companies: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in con.execute(
            """
            SELECT c.id AS award_id, 'contract' AS kind, c.winner_company_id AS company_id,
                   c.organism_id, c.territory_id, c.ccaa_code,
                   COALESCE(c.award_amount, c.estimated_value, c.budget_no_vat) AS amount,
                   COALESCE(c.awarded_at, c.published_at) AS award_date,
                   t.ccaa_code AS terr_ccaa
            FROM contracts c
            LEFT JOIN territories t ON t.id = c.territory_id
            WHERE c.winner_company_id IS NOT NULL
            """
        ).fetchall():
            awarded_companies[r["company_id"]].append(dict(r))

        for r in con.execute(
            """
            SELECT s.id AS award_id, 'subsidy' AS kind, s.beneficiary_company_id AS company_id,
                   s.organism_id, s.territory_id, s.ccaa_code,
                   s.amount AS amount,
                   COALESCE(s.granted_at, s.registered_at) AS award_date,
                   t.ccaa_code AS terr_ccaa
            FROM subsidies s
            LEFT JOIN territories t ON t.id = s.territory_id
            WHERE s.beneficiary_company_id IS NOT NULL
            """
        ).fetchall():
            awarded_companies[r["company_id"]].append(dict(r))

        # ------------------------------------------------------------------
        # Rule 1: shared_director_contractors
        # ------------------------------------------------------------------
        for r in con.execute(
            """
            SELECT cr1.person_id, p.full_name, p.homonym_risk,
                   cr1.company_id AS c1_id, c1.name AS c1_name, cr1.role AS role_1,
                   cr2.company_id AS c2_id, c2.name AS c2_name, cr2.role AS role_2
            FROM company_roles cr1
            JOIN company_roles cr2
              ON cr1.person_id = cr2.person_id
             AND cr1.company_id < cr2.company_id
            JOIN people p ON p.id = cr1.person_id
            JOIN companies c1 ON c1.id = cr1.company_id
            JOIN companies c2 ON c2.id = cr2.company_id
            """
        ).fetchall():
            c1_awards = awarded_companies.get(r["c1_id"])
            c2_awards = awarded_companies.get(r["c2_id"])
            if not c1_awards or not c2_awards:
                continue
            conf = 0.48 if r["homonym_risk"] else 0.74
            _emit(
                "company",
                r["c1_id"],
                "company",
                r["c2_id"],
                "shared_director_contractors",
                conf,
                2,
                [
                    {"type": "company", "id": r["c1_id"], "label": r["c1_name"]},
                    {"type": "person", "id": r["person_id"], "label": r["full_name"] or r["person_id"], "role": r["role_1"]},
                    {"type": "company", "id": r["c2_id"], "label": r["c2_name"], "role": r["role_2"]},
                ],
                {
                    "person_id": r["person_id"],
                    "person_name": r["full_name"],
                    "homonym_risk": bool(r["homonym_risk"]),
                    "role_1": r["role_1"],
                    "role_2": r["role_2"],
                    "company_1_awards": [a["award_id"] for a in c1_awards[:10]],
                    "company_2_awards": [a["award_id"] for a in c2_awards[:10]],
                },
            )

        # ------------------------------------------------------------------
        # Rule 2: same_address_cluster
        # ------------------------------------------------------------------
        addr_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in con.execute(
            """
            SELECT id, name, domicilio, domicilio_norm
            FROM companies
            WHERE domicilio_norm IS NOT NULL AND length(domicilio_norm) >= 8
            """
        ).fetchall():
            if r["id"] in awarded_companies:
                addr_groups[r["domicilio_norm"]].append(dict(r))

        for dom_norm, comps in addr_groups.items():
            if len(comps) < 2:
                continue
            comps.sort(key=lambda x: x["id"])
            conf = 0.68 if len(comps) <= 5 else 0.46
            for i in range(len(comps)):
                for j in range(i + 1, min(len(comps), i + 15)):
                    c1, c2 = comps[i], comps[j]
                    _emit(
                        "company",
                        c1["id"],
                        "company",
                        c2["id"],
                        "same_address_cluster",
                        conf,
                        2,
                        [
                            {"type": "company", "id": c1["id"], "label": c1["name"]},
                            {"type": "address", "label": dom_norm},
                            {"type": "company", "id": c2["id"], "label": c2["name"]},
                        ],
                        {
                            "domicilio_norm": dom_norm,
                            "cluster_size": len(comps),
                            "c1_domicilio": c1["domicilio"],
                            "c2_domicilio": c2["domicilio"],
                            "c1_awards": [a["award_id"] for a in awarded_companies[c1["id"]][:5]],
                            "c2_awards": [a["award_id"] for a in awarded_companies[c2["id"]][:5]],
                        },
                    )

        # ------------------------------------------------------------------
        # Rule 3: electoral_candidate_to_awardee
        # ------------------------------------------------------------------
        for r in con.execute(
            """
            SELECT ec.id AS candidacy_id, ec.person_id, p.full_name, p.homonym_risk,
                   ec.party_name, ec.election_type, ec.year,
                   ec.territory_id AS ec_territory_id, t.ccaa_code AS ec_ccaa_code,
                   cr.company_id, c.name AS company_name, cr.role
            FROM electoral_candidacies ec
            JOIN people p ON p.id = ec.person_id
            JOIN company_roles cr ON cr.person_id = ec.person_id
            JOIN companies c ON c.id = cr.company_id
            LEFT JOIN territories t ON t.id = ec.territory_id
            """
        ).fetchall():
            awards = awarded_companies.get(r["company_id"])
            if not awards:
                continue
            same_terr = any(
                (r["ec_territory_id"] and a["territory_id"] == r["ec_territory_id"])
                or (r["ec_ccaa_code"] and (a["ccaa_code"] or a["terr_ccaa"]) == r["ec_ccaa_code"])
                for a in awards
            )
            conf = 0.82 if same_terr else 0.62
            if r["homonym_risk"]:
                conf -= 0.15
            _emit(
                "person",
                r["person_id"],
                "company",
                r["company_id"],
                "electoral_candidate_to_awardee",
                conf,
                2,
                [
                    {"type": "person", "id": r["person_id"], "label": r["full_name"] or r["person_id"]},
                    {"type": "electoral_candidacy", "id": r["candidacy_id"], "party": r["party_name"], "year": r["year"]},
                    {"type": "company", "id": r["company_id"], "label": r["company_name"], "role": r["role"]},
                    {"type": awards[0]["kind"], "id": awards[0]["award_id"], "organism_id": awards[0]["organism_id"]},
                ],
                {
                    "candidacy_id": r["candidacy_id"],
                    "party_name": r["party_name"],
                    "election_type": r["election_type"],
                    "year": r["year"],
                    "role": r["role"],
                    "same_territory": same_terr,
                    "homonym_risk": bool(r["homonym_risk"]),
                    "award_ids": [a["award_id"] for a in awards[:10]],
                },
            )

        # ------------------------------------------------------------------
        # Rule 4: revolving_door_official
        # ------------------------------------------------------------------
        for r in con.execute(
            """
            SELECT po.id AS official_id, po.person_id, p.full_name, p.homonym_risk,
                   po.role_title, po.role_category, po.organism_id AS off_org_id,
                   po.territory_id AS off_terr_id, t.ccaa_code AS off_ccaa_code,
                   po.start_date, po.end_date, po.is_active, po.post_cessation_activity,
                   cr.company_id, c.name AS company_name, cr.role AS company_role, cr.borme_date
            FROM public_officials po
            JOIN people p ON p.id = po.person_id
            JOIN company_roles cr ON cr.person_id = po.person_id
            JOIN companies c ON c.id = cr.company_id
            LEFT JOIN territories t ON t.id = po.territory_id
            """
        ).fetchall():
            awards = awarded_companies.get(r["company_id"])
            if not awards:
                continue
            same_org = any(r["off_org_id"] and a["organism_id"] == r["off_org_id"] for a in awards)
            same_ccaa = any(
                r["off_ccaa_code"] and (a["ccaa_code"] or a["terr_ccaa"]) == r["off_ccaa_code"]
                for a in awards
            )
            within_24m = False
            if r["end_date"] and r["borme_date"]:
                try:
                    d_end = datetime.strptime(r["end_date"][:10], "%Y-%m-%d").date()
                    d_borme = datetime.strptime(r["borme_date"][:10], "%Y-%m-%d").date()
                    if 0 <= (d_borme - d_end).days <= 730:
                        within_24m = True
                except ValueError:
                    pass

            if same_org:
                conf = 0.88
            elif within_24m:
                conf = 0.84
            elif same_ccaa:
                conf = 0.72
            else:
                conf = 0.58
            if r["homonym_risk"]:
                conf -= 0.15

            _emit(
                "person",
                r["person_id"],
                "company",
                r["company_id"],
                "revolving_door_official",
                conf,
                3,
                [
                    {"type": "person", "id": r["person_id"], "label": r["full_name"] or r["person_id"]},
                    {"type": "public_official", "id": r["official_id"], "role": r["role_title"], "organism_id": r["off_org_id"]},
                    {"type": "company", "id": r["company_id"], "label": r["company_name"], "role": r["company_role"]},
                    {"type": awards[0]["kind"], "id": awards[0]["award_id"], "organism_id": awards[0]["organism_id"]},
                ],
                {
                    "official_id": r["official_id"],
                    "role_title": r["role_title"],
                    "role_category": r["role_category"],
                    "off_organism_id": r["off_org_id"],
                    "company_role": r["company_role"],
                    "same_organism": same_org,
                    "same_ccaa": same_ccaa,
                    "within_24_months_of_cessation": within_24m,
                    "post_cessation_activity": r["post_cessation_activity"],
                    "homonym_risk": bool(r["homonym_risk"]),
                    "award_ids": [a["award_id"] for a in awards[:10]],
                },
            )

        # ------------------------------------------------------------------
        # Rule 5: new_company_rapid_award (< 180 days from constitution)
        # ------------------------------------------------------------------
        for r in con.execute(
            """
            SELECT c.id AS company_id, c.name AS company_name, c.constitution_date,
                   ctr.id AS award_id, 'contract' AS award_kind, ctr.organism_id,
                   COALESCE(ctr.awarded_at, ctr.published_at) AS award_date,
                   CAST(julianday(substr(COALESCE(ctr.awarded_at, ctr.published_at), 1, 10))
                        - julianday(substr(c.constitution_date, 1, 10)) AS INTEGER) AS days_diff
            FROM companies c
            JOIN contracts ctr ON ctr.winner_company_id = c.id
            WHERE c.constitution_date IS NOT NULL
              AND COALESCE(ctr.awarded_at, ctr.published_at) IS NOT NULL
              AND length(c.constitution_date) >= 10
              AND length(COALESCE(ctr.awarded_at, ctr.published_at)) >= 10
              AND (julianday(substr(COALESCE(ctr.awarded_at, ctr.published_at), 1, 10))
                   - julianday(substr(c.constitution_date, 1, 10))) BETWEEN 0 AND 179
            UNION ALL
            SELECT c.id AS company_id, c.name AS company_name, c.constitution_date,
                   sub.id AS award_id, 'subsidy' AS award_kind, sub.organism_id,
                   COALESCE(sub.granted_at, sub.registered_at) AS award_date,
                   CAST(julianday(substr(COALESCE(sub.granted_at, sub.registered_at), 1, 10))
                        - julianday(substr(c.constitution_date, 1, 10)) AS INTEGER) AS days_diff
            FROM companies c
            JOIN subsidies sub ON sub.beneficiary_company_id = c.id
            WHERE c.constitution_date IS NOT NULL
              AND COALESCE(sub.granted_at, sub.registered_at) IS NOT NULL
              AND length(c.constitution_date) >= 10
              AND length(COALESCE(sub.granted_at, sub.registered_at)) >= 10
              AND (julianday(substr(COALESCE(sub.granted_at, sub.registered_at), 1, 10))
                   - julianday(substr(c.constitution_date, 1, 10))) BETWEEN 0 AND 179
            """
        ).fetchall():
            conf = 0.85 if r["days_diff"] < 60 else 0.74
            _emit(
                "company",
                r["company_id"],
                r["award_kind"],
                r["award_id"],
                "new_company_rapid_award",
                conf,
                2,
                [
                    {"type": "company", "id": r["company_id"], "label": r["company_name"], "constitution_date": r["constitution_date"]},
                    {"type": r["award_kind"], "id": r["award_id"], "award_date": r["award_date"], "organism_id": r["organism_id"]},
                ],
                {
                    "constitution_date": r["constitution_date"],
                    "award_date": r["award_date"],
                    "days_since_constitution": r["days_diff"],
                    "organism_id": r["organism_id"],
                },
            )

        # ------------------------------------------------------------------
        # Rule 6: low_capital_high_award (capital <= 10,000, award >= 100,000)
        # ------------------------------------------------------------------
        for r in con.execute(
            """
            SELECT c.id AS company_id, c.name AS company_name, c.capital_euros,
                   ctr.id AS contract_id, ctr.organism_id, ctr.title,
                   COALESCE(ctr.award_amount, ctr.estimated_value, ctr.budget_no_vat) AS award_val
            FROM companies c
            JOIN contracts ctr ON ctr.winner_company_id = c.id
            WHERE c.capital_euros IS NOT NULL
              AND c.capital_euros <= 10000
              AND COALESCE(ctr.award_amount, ctr.estimated_value, ctr.budget_no_vat, 0) >= 100000
            """
        ).fetchall():
            ratio = r["award_val"] / max(r["capital_euros"], 1.0)
            conf = 0.84 if ratio >= 50 else 0.75
            _emit(
                "company",
                r["company_id"],
                "contract",
                r["contract_id"],
                "low_capital_high_award",
                conf,
                2,
                [
                    {"type": "company", "id": r["company_id"], "label": r["company_name"], "capital_euros": r["capital_euros"]},
                    {"type": "contract", "id": r["contract_id"], "award_amount": r["award_val"], "organism_id": r["organism_id"]},
                ],
                {
                    "capital_euros": r["capital_euros"],
                    "award_amount": r["award_val"],
                    "award_to_capital_ratio": round(ratio, 2),
                    "organism_id": r["organism_id"],
                },
            )

        # ------------------------------------------------------------------
        # Rule 7: insolvency_or_dissolution_award
        # ------------------------------------------------------------------
        # Map companies with dissolved/insolvent status or BORME disolucion/concurso events
        distressed_events: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in con.execute(
            """
            SELECT cr.company_id, be.id AS boe_event_id, be.event_type, be.published_at
            FROM company_roles cr
            JOIN boe_events be ON be.id = cr.boe_event_id
            WHERE be.gazette = 'BORME' AND be.event_type IN ('disolucion', 'concurso')
            """
        ).fetchall():
            distressed_events[r["company_id"]].append(dict(r))

        for r in con.execute(
            """
            SELECT c.id AS company_id, c.name AS company_name, c.status, c.raw_ref,
                   be.id AS direct_event_id, be.event_type AS direct_event_type, be.published_at AS direct_event_date
            FROM companies c
            LEFT JOIN boe_events be ON be.id = c.raw_ref AND be.event_type IN ('disolucion', 'concurso')
            WHERE c.status IN ('dissolved', 'insolvent') OR be.id IS NOT NULL
            """
        ).fetchall():
            cid = r["company_id"]
            if r["direct_event_id"]:
                distressed_events[cid].append(
                    {
                        "company_id": cid,
                        "boe_event_id": r["direct_event_id"],
                        "event_type": r["direct_event_type"],
                        "published_at": r["direct_event_date"],
                    }
                )
            elif cid not in distressed_events:
                distressed_events[cid].append(
                    {
                        "company_id": cid,
                        "boe_event_id": None,
                        "event_type": r["status"],
                        "published_at": None,
                    }
                )

        for cid, evs in distressed_events.items():
            awards = awarded_companies.get(cid)
            if not awards:
                continue
            comp_row = con.execute("SELECT name, status FROM companies WHERE id = ?", (cid,)).fetchone()
            for a in awards:
                matched_ev = None
                for ev in evs:
                    if not ev.get("published_at") or not a.get("award_date"):
                        matched_ev = ev
                        break
                    try:
                        d1 = datetime.strptime(ev["published_at"][:10], "%Y-%m-%d").date()
                        d2 = datetime.strptime(a["award_date"][:10], "%Y-%m-%d").date()
                        if abs((d2 - d1).days) <= 365:
                            matched_ev = ev
                            break
                    except ValueError:
                        matched_ev = ev
                        break
                if matched_ev:
                    _emit(
                        "company",
                        cid,
                        a["kind"],
                        a["award_id"],
                        "insolvency_or_dissolution_award",
                        0.86,
                        2,
                        [
                            {"type": "company", "id": cid, "label": comp_row["name"], "status": comp_row["status"]},
                            {"type": "boe_event", "id": matched_ev.get("boe_event_id"), "event_type": matched_ev["event_type"]},
                            {"type": a["kind"], "id": a["award_id"], "award_date": a["award_date"]},
                        ],
                        {
                            "company_status": comp_row["status"],
                            "boe_event_id": matched_ev.get("boe_event_id"),
                            "distress_event_type": matched_ev["event_type"],
                            "distress_date": matched_ev.get("published_at"),
                            "award_date": a["award_date"],
                            "organism_id": a["organism_id"],
                        },
                    )

        # ------------------------------------------------------------------
        # Rule 8: contract_splitting_cluster
        # ------------------------------------------------------------------
        minor_clusters: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for r in con.execute(
            """
            SELECT id, organism_id, winner_company_id, contract_type,
                   COALESCE(award_amount, estimated_value, budget_no_vat, 0) AS amt,
                   substr(COALESCE(awarded_at, published_at, ''), 1, 4) AS yr
            FROM contracts
            WHERE winner_company_id IS NOT NULL
              AND (is_minor_contract = 1 OR lower(COALESCE(procedure_type, '')) = 'menor')
            """
        ).fetchall():
            yr = r["yr"] or "unknown"
            minor_clusters[(r["organism_id"], r["winner_company_id"], yr)].append(dict(r))

        for (org_id, comp_id, yr), ctrs in minor_clusters.items():
            if len(ctrs) < 3:
                continue
            total_amt = sum(float(c["amt"] or 0.0) for c in ctrs)
            is_works = all((c["contract_type"] or "").lower() == "obras" for c in ctrs)
            threshold = 40000.0 if is_works else 15000.0
            if total_amt < 0.8 * threshold:
                continue
            conf = 0.82 if total_amt >= threshold else 0.62
            _emit(
                "organism",
                org_id,
                "company",
                comp_id,
                "contract_splitting_cluster",
                conf,
                2,
                [
                    {"type": "organism", "id": org_id},
                    {"type": "contracts_cluster", "count": len(ctrs), "year": yr, "total_amount": round(total_amt, 2)},
                    {"type": "company", "id": comp_id},
                ],
                {
                    "year": yr,
                    "contract_count": len(ctrs),
                    "total_amount": round(total_amt, 2),
                    "lcsp_threshold": threshold,
                    "contract_ids": [c["id"] for c in ctrs[:25]],
                },
            )

        # ------------------------------------------------------------------
        # Rule 9: opaque_subsidy_unmasked
        # ------------------------------------------------------------------
        for r in con.execute(
            """
            SELECT s1.id AS masked_id, s1.bdns_convocatoria_id, s1.amount AS masked_amt,
                   s1.granted_at AS masked_date, s1.beneficiary_name_raw AS masked_name,
                   s2.id AS clear_id, s2.amount AS clear_amt, s2.granted_at AS clear_date,
                   s2.beneficiary_company_id, s2.beneficiary_person_id,
                   s2.beneficiary_name_raw AS clear_name, s2.beneficiary_nif_raw AS clear_nif
            FROM subsidies s1
            JOIN subsidies s2
              ON s1.id != s2.id
             AND s1.bdns_convocatoria_id = s2.bdns_convocatoria_id
            WHERE s1.bdns_convocatoria_id IS NOT NULL
              AND (s1.is_masked_beneficiary = 1
                   OR COALESCE(s1.beneficiary_nif_raw, '') LIKE '%*%'
                   OR upper(COALESCE(s1.beneficiary_name_raw, '')) LIKE '%NO PUBLICABLE%')
              AND s2.is_masked_beneficiary = 0
              AND (s2.beneficiary_company_id IS NOT NULL OR s2.beneficiary_person_id IS NOT NULL)
              AND s1.amount IS NOT NULL AND s2.amount IS NOT NULL
              AND abs(s1.amount - s2.amount) <= 1.0
            """
        ).fetchall():
            if r["masked_date"] and r["clear_date"]:
                try:
                    d1 = datetime.strptime(r["masked_date"][:10], "%Y-%m-%d").date()
                    d2 = datetime.strptime(r["clear_date"][:10], "%Y-%m-%d").date()
                    if abs((d1 - d2).days) > 30:
                        continue
                except ValueError:
                    pass
            dst_type = "company" if r["beneficiary_company_id"] else "person"
            dst_id = r["beneficiary_company_id"] or r["beneficiary_person_id"]
            _emit(
                "subsidy",
                r["masked_id"],
                dst_type,
                dst_id,
                "opaque_subsidy_unmasked",
                0.78,
                2,
                [
                    {"type": "subsidy", "id": r["masked_id"], "label": r["masked_name"] or "Beneficiario enmascarado"},
                    {"type": "subsidy", "id": r["clear_id"], "bdns": r["bdns_convocatoria_id"], "amount": r["clear_amt"]},
                    {"type": dst_type, "id": dst_id, "label": r["clear_name"]},
                ],
                {
                    "bdns_convocatoria_id": r["bdns_convocatoria_id"],
                    "masked_subsidy_id": r["masked_id"],
                    "matched_bdns_subsidy_id": r["clear_id"],
                    "amount": r["clear_amt"],
                    "clear_name": r["clear_name"],
                    "clear_nif": r["clear_nif"],
                },
            )

        with con:
            con.execute("DELETE FROM entity_links WHERE created_by = 'weak_link_engine'")
            con.executemany(
                """
                INSERT INTO entity_links (
                    id, src_type, src_id, dst_type, dst_id, link_kind,
                    relation_code, confidence, hop_count, path_json, evidence_json,
                    created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    confidence = excluded.confidence,
                    hop_count = excluded.hop_count,
                    path_json = excluded.path_json,
                    evidence_json = excluded.evidence_json,
                    created_by = excluded.created_by,
                    created_at = excluded.created_at
                """,
                rows_to_insert,
            )

        total_weak = con.execute(
            "SELECT count(*) FROM entity_links WHERE link_kind = 'inferred_weak'"
        ).fetchone()[0]

        return {
            "weak_links_written": len(rows_to_insert),
            "total_weak_links": total_weak,
            "by_rule": dict(rule_counts),
        }
    finally:
        con.close()


def _hydrate_node(con: sqlite3.Connection, node_type: str, node_id: str) -> dict[str, Any] | None:
    if node_type == "organism":
        r = con.execute(
            "SELECT id, name, dir3_code, nif, admin_level, territory_id FROM public_organisms WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not r:
            return None
        return {
            "type": "organism",
            "id": r["id"],
            "label": r["name"],
            "subtitle": " · ".join(p for p in (r["dir3_code"], r["nif"], r["admin_level"]) if p),
            "territory_id": r["territory_id"],
        }
    if node_type == "company":
        r = con.execute(
            "SELECT id, name, nif, status, capital_euros, domicilio, territory_id FROM companies WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not r:
            return None
        return {
            "type": "company",
            "id": r["id"],
            "label": r["name"],
            "subtitle": " · ".join(p for p in (r["nif"], r["status"]) if p),
            "capital_euros": r["capital_euros"],
            "territory_id": r["territory_id"],
        }
    if node_type == "person":
        r = con.execute(
            "SELECT id, full_name, borme_persona_hash, is_deanonymized, deanonymized_method, homonym_risk FROM people WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not r:
            return None
        label = r["full_name"] or f"Persona BORME ({r['borme_persona_hash']})"
        return {
            "type": "person",
            "id": r["id"],
            "label": label,
            "subtitle": r["deanonymized_method"] or "",
            "is_deanonymized": bool(r["is_deanonymized"]),
            "homonym_risk": bool(r["homonym_risk"]),
        }
    if node_type == "contract":
        r = con.execute(
            "SELECT id, title, expediente, award_amount, awarded_at, is_minor_contract FROM contracts WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not r:
            return None
        return {
            "type": "contract",
            "id": r["id"],
            "label": r["title"],
            "subtitle": r["expediente"] or "",
            "award_amount": r["award_amount"],
            "awarded_at": r["awarded_at"],
        }
    if node_type == "subsidy":
        r = con.execute(
            "SELECT id, title, bdns_convocatoria_id, amount, granted_at, is_masked_beneficiary FROM subsidies WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not r:
            return None
        return {
            "type": "subsidy",
            "id": r["id"],
            "label": r["title"],
            "subtitle": r["bdns_convocatoria_id"] or "",
            "amount": r["amount"],
            "granted_at": r["granted_at"],
        }
    if node_type == "territory":
        r = con.execute(
            "SELECT id, name, level, code FROM territories WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not r:
            return None
        return {
            "type": "territory",
            "id": r["id"],
            "label": r["name"],
            "subtitle": f"{r['level']} ({r['code']})",
        }
    if node_type == "boe_event":
        r = con.execute(
            "SELECT id, title, gazette, section, published_at, event_type FROM boe_events WHERE id = ?",
            (node_id,),
        ).fetchone()
        if not r:
            return None
        return {
            "type": "boe_event",
            "id": r["id"],
            "label": r["title"],
            "subtitle": f"{r['gazette']} {r['section'] or ''} · {r['published_at']}",
        }
    return None


def explore_graph(
    con: sqlite3.Connection,
    *,
    node_type: str,
    node_id: str,
    max_hops: int = 2,
    include_inferred: bool = True,
    limit: int = 100,
) -> dict[str, Any]:
    """
    BFS / multi-hop graph explorer over `entity_links`.

    Distinguishes `direct` vs `inferred_weak` edges and returns hydrated `nodes`,
    `edges`, and `paths` with evidence.
    """
    if node_type not in _NODE_TYPES:
        raise ValueError(f"Unsupported node_type={node_type!r}; expected one of {sorted(_NODE_TYPES)}")

    hops_cap = max(1, min(int(max_hops), 5))
    edge_cap = max(1, min(int(limit), 500))

    root_info = _hydrate_node(con, node_type, node_id)
    if root_info is None:
        return {
            "found": False,
            "root": {"type": node_type, "id": node_id},
            "nodes": [],
            "edges": [],
            "paths": [],
        }

    root_key = (node_type, node_id)
    nodes_map: dict[tuple[str, str], dict[str, Any]] = {root_key: {**root_info, "hop": 0}}
    edges_map: dict[str, dict[str, Any]] = {}
    paths: list[dict[str, Any]] = []

    # Queue entries: (cur_type, cur_id, depth, node_chain, edge_chain)
    queue: deque[tuple[str, str, int, list[dict[str, str]], list[str]]] = deque()
    queue.append((node_type, node_id, 0, [{"type": node_type, "id": node_id}], []))
    visited_depth: dict[tuple[str, str], int] = {root_key: 0}

    kind_clause = "" if include_inferred else "AND link_kind = 'direct'"

    while queue and len(edges_map) < edge_cap:
        cur_type, cur_id, depth, node_chain, edge_chain = queue.popleft()
        if depth >= hops_cap:
            continue
        # Avoid exploding BFS across country-level root hub
        if depth > 0 and cur_type == "territory" and cur_id == "es:country:es":
            continue

        rows = con.execute(
            f"""
            SELECT id, src_type, src_id, dst_type, dst_id, link_kind,
                   relation_code, confidence, hop_count, path_json, evidence_json, created_by
            FROM entity_links
            WHERE ((src_type = ? AND src_id = ?) OR (dst_type = ? AND dst_id = ?))
              {kind_clause}
            ORDER BY CASE WHEN link_kind = 'inferred_weak' THEN 0 ELSE 1 END, confidence DESC, id
            LIMIT ?
            """,
            (cur_type, cur_id, cur_type, cur_id, edge_cap),
        ).fetchall()

        for row in rows:
            if len(edges_map) >= edge_cap:
                break
            if row["src_type"] == cur_type and row["src_id"] == cur_id:
                nbr_type, nbr_id = row["dst_type"], row["dst_id"]
            else:
                nbr_type, nbr_id = row["src_type"], row["src_id"]

            nbr_key = (nbr_type, nbr_id)
            if nbr_key not in nodes_map:
                hydrated = _hydrate_node(con, nbr_type, nbr_id)
                if hydrated is None:
                    continue
                nodes_map[nbr_key] = {**hydrated, "hop": depth + 1}

            eid = row["id"]
            if eid not in edges_map:
                try:
                    parsed_path = json.loads(row["path_json"])
                except Exception:
                    parsed_path = []
                try:
                    parsed_ev = json.loads(row["evidence_json"])
                except Exception:
                    parsed_ev = {}
                edges_map[eid] = {
                    "id": eid,
                    "src_type": row["src_type"],
                    "src_id": row["src_id"],
                    "dst_type": row["dst_type"],
                    "dst_id": row["dst_id"],
                    "link_kind": row["link_kind"],
                    "relation_code": row["relation_code"],
                    "confidence": row["confidence"],
                    "hop_count": row["hop_count"],
                    "path": parsed_path,
                    "evidence": parsed_ev,
                    "created_by": row["created_by"],
                }

            next_depth = depth + 1
            if nbr_key not in visited_depth:
                visited_depth[nbr_key] = next_depth
                new_node_chain = node_chain + [{"type": nbr_type, "id": nbr_id}]
                new_edge_chain = edge_chain + [eid]
                paths.append(
                    {
                        "target": {"type": nbr_type, "id": nbr_id, "label": nodes_map[nbr_key]["label"]},
                        "hops": next_depth,
                        "contains_inferred": any(
                            edges_map[e]["link_kind"] == "inferred_weak" for e in new_edge_chain
                        ),
                        "nodes": new_node_chain,
                        "edge_ids": new_edge_chain,
                    }
                )
                if next_depth < hops_cap:
                    queue.append((nbr_type, nbr_id, next_depth, new_node_chain, new_edge_chain))

    return {
        "found": True,
        "root": root_info,
        "nodes": list(nodes_map.values()),
        "edges": list(edges_map.values()),
        "paths": paths,
    }
