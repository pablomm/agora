"""
Entity cross-linker and direct-relationship graph materializer for `investigation.sqlite`.

`rebuild_links(db_path=None)`:
1. Cross-links & merges de-anonymized people (`pers:hash:...` -> `pers:norm:...`) and
   uniquely matched companies (`comp:borme:...`/`comp:norm:...` -> `comp:nif:...`)
   via `InvestigationLoader.merge_person` / `merge_company`.
2. Backfills missing FK links on `contracts` / `subsidies` / `boe_events` where exact
   NIF or unique normalized name matches exist.
3. Materializes verified `direct` (`confidence = 1.0`, `hop_count = 1`) edges in
   `entity_links` from explicit FK relationships, ensuring zero orphan endpoints
   and strict idempotency across repeated runs.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import connect

REPO = Path(__file__).resolve().parents[3]
PIPELINES_DIR = REPO / "pipelines"
if str(PIPELINES_DIR) not in sys.path:
    sys.path.insert(0, str(PIPELINES_DIR))

from common.db_loader import InvestigationLoader  # noqa: E402
from common.normalize import (  # noqa: E402
    make_person_id,
    normalize_company_name,
    normalize_nif,
    sha1_12,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _link_id(
    src_type: str,
    src_id: str,
    dst_type: str,
    dst_id: str,
    link_kind: str,
    relation_code: str,
) -> str:
    return f"link:{sha1_12(f'{src_type}|{src_id}|{dst_type}|{dst_id}|{link_kind}|{relation_code}')}"


def _cross_link_entities(loader: InvestigationLoader) -> dict[str, int]:
    """Merge de-anonymized people and uniquely matched companies, and backfill FKs."""
    people_merged = 0
    companies_merged = 0
    fks_backfilled = 0

    # 1. Merge any pers:hash:* rows that already gained a full_name
    resolved_hashes = loader.con.execute(
        """
        SELECT id, full_name, deanonymized_method
        FROM people
        WHERE id LIKE 'pers:hash:%'
          AND full_name IS NOT NULL
          AND trim(full_name) != ''
        """
    ).fetchall()
    for row in resolved_hashes:
        canon_id = make_person_id(name=row["full_name"])
        loader.merge_person(
            row["id"],
            canon_id,
            full_name=row["full_name"],
            deanonymized_method=row["deanonymized_method"] or "boe_pdf_xml_match",
        )
        people_merged += 1

    # 2. Merge comp:borme:* or comp:norm:* into unique comp:nif:* with matching name_norm & province
    nif_companies = loader.con.execute(
        """
        SELECT id, nif, name_norm, province_code
        FROM companies
        WHERE id LIKE 'comp:nif:%' AND nif IS NOT NULL
        """
    ).fetchall()
    by_norm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    nif_to_cid: dict[str, str] = {}
    for r in nif_companies:
        nif_to_cid[r["nif"]] = r["id"]
        if r["name_norm"]:
            by_norm[r["name_norm"]].append(dict(r))

    stub_companies = loader.con.execute(
        """
        SELECT id, nif, name, name_norm, province_code
        FROM companies
        WHERE id NOT LIKE 'comp:nif:%'
        """
    ).fetchall()
    for stub in stub_companies:
        # Case A: stub somehow already has a NIF matching a canonical comp:nif:*
        stub_nif = normalize_nif(stub["nif"])
        if stub_nif:
            target_cid = nif_to_cid.get(stub_nif) or f"comp:nif:{stub_nif}"
            loader.merge_company(stub["id"], target_cid, nif=stub_nif, name=stub["name"])
            nif_to_cid[stub_nif] = target_cid
            companies_merged += 1
            continue

        # Case B: unique comp:nif:* match on name_norm (>= 6 chars) and compatible province
        nm = stub["name_norm"]
        if not nm or len(nm) < 6:
            continue
        cands = by_norm.get(nm) or []
        if len(cands) == 1:
            cand = cands[0]
            if (
                not stub["province_code"]
                or not cand["province_code"]
                or stub["province_code"] == cand["province_code"]
            ):
                loader.merge_company(
                    stub["id"],
                    cand["id"],
                    nif=cand["nif"],
                    name=stub["name"],
                )
                companies_merged += 1

    # 3. Backfill missing winner_company_id / beneficiary_company_id by NIF or unique name_norm
    all_nif_map = {
        r["nif"]: r["id"]
        for r in loader.con.execute("SELECT id, nif FROM companies WHERE nif IS NOT NULL").fetchall()
    }
    name_groups: dict[str, list[str]] = defaultdict(list)
    for r in loader.con.execute("SELECT id, name_norm FROM companies WHERE name_norm IS NOT NULL").fetchall():
        name_groups[r["name_norm"]].append(r["id"])
    unique_name_map = {nm: cids[0] for nm, cids in name_groups.items() if len(cids) == 1 and len(nm) >= 6}

    with loader.con:
        for ctr in loader.con.execute(
            """
            SELECT id, winner_nif_raw, winner_name_raw
            FROM contracts
            WHERE winner_company_id IS NULL
              AND (winner_nif_raw IS NOT NULL OR winner_name_raw IS NOT NULL)
            """
        ).fetchall():
            cid = None
            wnif = normalize_nif(ctr["winner_nif_raw"])
            if wnif and wnif in all_nif_map:
                cid = all_nif_map[wnif]
            elif ctr["winner_name_raw"]:
                wnorm = normalize_company_name(ctr["winner_name_raw"])
                if wnorm in unique_name_map:
                    cid = unique_name_map[wnorm]
            if cid:
                loader.con.execute(
                    "UPDATE contracts SET winner_company_id = ? WHERE id = ?",
                    (cid, ctr["id"]),
                )
                fks_backfilled += 1

        for sub in loader.con.execute(
            """
            SELECT id, beneficiary_nif_raw, beneficiary_name_raw
            FROM subsidies
            WHERE beneficiary_company_id IS NULL
              AND is_masked_beneficiary = 0
              AND (beneficiary_nif_raw IS NOT NULL OR beneficiary_name_raw IS NOT NULL)
            """
        ).fetchall():
            cid = None
            bnif = normalize_nif(sub["beneficiary_nif_raw"])
            if bnif and bnif in all_nif_map:
                cid = all_nif_map[bnif]
            elif sub["beneficiary_name_raw"]:
                bnorm = normalize_company_name(sub["beneficiary_name_raw"])
                if bnorm in unique_name_map:
                    cid = unique_name_map[bnorm]
            if cid:
                loader.con.execute(
                    "UPDATE subsidies SET beneficiary_company_id = ? WHERE id = ?",
                    (cid, sub["id"]),
                )
                fks_backfilled += 1

    return {
        "people_merged": people_merged,
        "companies_merged": companies_merged,
        "fks_backfilled": fks_backfilled,
    }


def rebuild_links(db_path: Path | str | None = None) -> dict[str, Any]:
    """
    Cross-link entities and rebuild all verified `direct` (`confidence = 1.0`, `hop_count = 1`)
    edges in `entity_links` idempotently.
    """
    with InvestigationLoader(db_path=db_path, auto_init=False) as loader:
        merge_stats = _cross_link_entities(loader)
        now = _utc_now()
        rows_to_insert: list[tuple[Any, ...]] = []
        seen_ids: set[str] = set()

        def _add(
            src_type: str,
            src_id: str,
            dst_type: str,
            dst_id: str,
            relation_code: str,
            evidence: dict[str, Any],
        ) -> None:
            lid = _link_id(src_type, src_id, dst_type, dst_id, "direct", relation_code)
            if lid in seen_ids:
                return
            seen_ids.add(lid)
            path = [
                {"type": src_type, "id": src_id},
                {"relation": relation_code, "kind": "direct"},
                {"type": dst_type, "id": dst_id},
            ]
            rows_to_insert.append(
                (
                    lid,
                    src_type,
                    src_id,
                    dst_type,
                    dst_id,
                    "direct",
                    relation_code,
                    1.0,
                    1,
                    json.dumps(path, ensure_ascii=False),
                    json.dumps(evidence, ensure_ascii=False),
                    "etl",
                    now,
                )
            )

        # 1. Contracts -> organisms, companies, people, territories
        for r in loader.con.execute(
            """
            SELECT c.id, c.organism_id, c.winner_company_id, c.winner_person_id,
                   c.territory_id, c.award_amount, c.awarded_at, c.expediente, c.source_id
            FROM contracts c
            JOIN public_organisms o ON o.id = c.organism_id
            """
        ).fetchall():
            ev_base = {
                "contract_id": r["id"],
                "expediente": r["expediente"],
                "award_amount": r["award_amount"],
                "awarded_at": r["awarded_at"],
                "source_id": r["source_id"],
            }
            _add("organism", r["organism_id"], "contract", r["id"], "awarding_organism", ev_base)
            if r["winner_company_id"]:
                _add("company", r["winner_company_id"], "contract", r["id"], "won_contract", ev_base)
            if r["winner_person_id"]:
                _add("person", r["winner_person_id"], "contract", r["id"], "won_contract_person", ev_base)
            if r["territory_id"]:
                _add("contract", r["id"], "territory", r["territory_id"], "contract_territory", ev_base)

        # 2. Subsidies -> organisms, companies, people, territories
        for r in loader.con.execute(
            """
            SELECT s.id, s.organism_id, s.beneficiary_company_id, s.beneficiary_person_id,
                   s.territory_id, s.amount, s.granted_at, s.bdns_convocatoria_id, s.source_id
            FROM subsidies s
            JOIN public_organisms o ON o.id = s.organism_id
            """
        ).fetchall():
            ev_base = {
                "subsidy_id": r["id"],
                "bdns_convocatoria_id": r["bdns_convocatoria_id"],
                "amount": r["amount"],
                "granted_at": r["granted_at"],
                "source_id": r["source_id"],
            }
            _add("organism", r["organism_id"], "subsidy", r["id"], "granting_organism", ev_base)
            if r["beneficiary_company_id"]:
                _add("company", r["beneficiary_company_id"], "subsidy", r["id"], "received_subsidy", ev_base)
            if r["beneficiary_person_id"]:
                _add("person", r["beneficiary_person_id"], "subsidy", r["id"], "received_subsidy_person", ev_base)
            if r["territory_id"]:
                _add("subsidy", r["id"], "territory", r["territory_id"], "subsidy_territory", ev_base)

        # 3. Company roles -> person -> company (+ boe_event)
        for r in loader.con.execute(
            """
            SELECT cr.id, cr.person_id, cr.company_id, cr.role, cr.action_type,
                   cr.borme_date, cr.is_active_inferred, cr.boe_event_id, cr.source_id
            FROM company_roles cr
            JOIN people p ON p.id = cr.person_id
            JOIN companies c ON c.id = cr.company_id
            """
        ).fetchall():
            ev = {
                "role_id": r["id"],
                "role": r["role"],
                "action_type": r["action_type"],
                "borme_date": r["borme_date"],
                "is_active_inferred": r["is_active_inferred"],
                "source_id": r["source_id"],
            }
            _add("person", r["person_id"], "company", r["company_id"], "company_officer", ev)
            if r["boe_event_id"]:
                _add("company", r["company_id"], "boe_event", r["boe_event_id"], "borme_act_for", ev)

        # 4. Electoral candidacies -> person -> territory (+ boe_event)
        for r in loader.con.execute(
            """
            SELECT ec.id, ec.person_id, ec.territory_id, ec.election_type, ec.election_date,
                   ec.year, ec.party_name, ec.position_order, ec.elected, ec.boe_event_id, ec.source_id
            FROM electoral_candidacies ec
            JOIN people p ON p.id = ec.person_id
            """
        ).fetchall():
            ev = {
                "candidacy_id": r["id"],
                "election_type": r["election_type"],
                "election_date": r["election_date"],
                "year": r["year"],
                "party_name": r["party_name"],
                "position_order": r["position_order"],
                "elected": r["elected"],
                "source_id": r["source_id"],
            }
            if r["territory_id"]:
                _add(
                    "person",
                    r["person_id"],
                    "territory",
                    r["territory_id"],
                    "electoral_candidate_in_territory",
                    ev,
                )
            if r["boe_event_id"]:
                _add("person", r["person_id"], "boe_event", r["boe_event_id"], "proclaimed_in_boe", ev)

        # 5. Public officials -> person -> organism (+ territory + boe_event)
        for r in loader.con.execute(
            """
            SELECT po.id, po.person_id, po.organism_id, po.territory_id, po.role_title,
                   po.role_category, po.start_date, po.end_date, po.is_active, po.boe_event_id, po.source_id
            FROM public_officials po
            JOIN people p ON p.id = po.person_id
            """
        ).fetchall():
            ev = {
                "official_id": r["id"],
                "role_title": r["role_title"],
                "role_category": r["role_category"],
                "start_date": r["start_date"],
                "end_date": r["end_date"],
                "is_active": r["is_active"],
                "source_id": r["source_id"],
            }
            if r["organism_id"]:
                _add("person", r["person_id"], "organism", r["organism_id"], "public_official_at", ev)
            if r["territory_id"]:
                _add("person", r["person_id"], "territory", r["territory_id"], "official_in_territory", ev)
            if r["boe_event_id"]:
                _add("person", r["person_id"], "boe_event", r["boe_event_id"], "appointed_in_boe", ev)

        # 6. BOE events -> organism / territory
        for r in loader.con.execute(
            """
            SELECT id, gazette, section, published_at, event_type, organism_id, territory_id, source_id
            FROM boe_events
            WHERE organism_id IS NOT NULL OR territory_id IS NOT NULL
            """
        ).fetchall():
            ev = {
                "boe_event_id": r["id"],
                "gazette": r["gazette"],
                "section": r["section"],
                "published_at": r["published_at"],
                "event_type": r["event_type"],
                "source_id": r["source_id"],
            }
            if r["organism_id"]:
                _add("boe_event", r["id"], "organism", r["organism_id"], "boe_event_organism", ev)
            if r["territory_id"]:
                _add("boe_event", r["id"], "territory", r["territory_id"], "boe_event_territory", ev)

        # 7. Organism parent hierarchy
        for r in loader.con.execute(
            """
            SELECT id, parent_id, dir3_code
            FROM public_organisms
            WHERE parent_id IS NOT NULL AND parent_id != id
            """
        ).fetchall():
            _add(
                "organism",
                r["id"],
                "organism",
                r["parent_id"],
                "parent_organism",
                {"child_dir3": r["dir3_code"]},
            )

        with loader.con:
            loader.con.execute("DELETE FROM entity_links WHERE created_by = 'etl'")
            loader.con.executemany(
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

        total_direct = loader.con.execute(
            "SELECT count(*) FROM entity_links WHERE link_kind = 'direct'"
        ).fetchone()[0]

    return {
        **merge_stats,
        "direct_links_written": len(rows_to_insert),
        "total_direct_links": total_direct,
    }
