"""
Verifiable BORME de-anonymization for pseudonymized `borme_cargos_pub` entries.

`borme_cargos_pub.parquet` hashes person names via:
    persona_hash = sha256(f"borme_2024:{NAME.strip().upper()}")[:16]

Two verifiable strategies are implemented:
1. `boe_pdf_xml_match`: Fetches official BORME XML/PDF from `boe.es` for linked
   `boe_events` (`pdf_filename` / `borme_id` / `num_entrada`), extracts candidate
   names from the matching entry, verifies `borme_2024_hash(candidate) == borme_persona_hash`,
   and atomically merges/updates via `InvestigationLoader.merge_person`.
2. `hash_lookup_verified`: Indexes all known people (electoral candidates, public
   officials, BOE appointees, existing `people` with Spanish name permutations)
   and verifies exact `borme_2024_hash(...)` matches, flagging `homonym_risk`
   when ambiguous.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

from common.db_loader import InvestigationLoader
from common.normalize import (
    borme_2024_hash,
    make_person_id,
    normalize_company_name,
    normalize_name,
    normalize_person_name,
    strip_accents,
)
from common.paths import raw_dir

from ._http import HttpStatusError, fetch_and_cache
from .borme import (
    BORME_XML_URL,
    borme_pdf_url_from_filename,
    parse_borme_section_a_pdf,
    parse_borme_section_a_xml,
)

log = logging.getLogger(__name__)

PIPELINE = "borme_boe"


def generate_name_variants(name: str) -> list[str]:
    """
    Generate realistic Spanish uppercase name permutations for `borme_2024_hash` matching:
    - raw stripped (uppercase + accent-folded uppercase)
    - comma-flipped (`APELLIDOS, NOMBRE` -> `NOMBRE APELLIDOS`)
    - token rotations between `NOMBRE APELLIDO1 APELLIDO2` and `APELLIDO1 APELLIDO2 NOMBRE`
      (including 2-word first names like `JOSE LUIS GARCIA LOPEZ` <-> `GARCIA LOPEZ JOSE LUIS`).
    """
    raw = re.sub(r"\s+", " ", name.strip())
    if not raw:
        return []

    seeds: list[str] = [raw]
    if "," in raw:
        left, right = [p.strip() for p in raw.split(",", 1)]
        if left and right:
            seeds.append(f"{right} {left}")
            seeds.append(f"{left} {right}")

    expanded: list[str] = []
    for seed in seeds:
        upper = seed.upper()
        folded = normalize_name(seed)
        for base in (upper, folded):
            if not base:
                continue
            expanded.append(base)
            tokens = base.split()
            n = len(tokens)
            if n == 3:
                # NOMBRE A1 A2 <-> A1 A2 NOMBRE
                expanded.append(f"{tokens[1]} {tokens[2]} {tokens[0]}")
                expanded.append(f"{tokens[2]} {tokens[0]} {tokens[1]}")
            elif n == 4:
                # N1 N2 A1 A2 <-> A1 A2 N1 N2, plus 1-first-name / 3-surname rotations
                expanded.append(f"{tokens[2]} {tokens[3]} {tokens[0]} {tokens[1]}")
                expanded.append(f"{tokens[1]} {tokens[2]} {tokens[3]} {tokens[0]}")
                expanded.append(f"{tokens[3]} {tokens[0]} {tokens[1]} {tokens[2]}")
            elif n >= 5:
                for split in (1, 2, n - 2, n - 1):
                    expanded.append(" ".join(tokens[split:] + tokens[:split]))

    # Deduplicate preserving order
    seen: set[str] = set()
    out: list[str] = []
    for v in expanded:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _extract_borme_doc_entries(
    *,
    borme_id: str,
    borme_date: str | None,
    source_url: str | None,
    cache_dir: Path,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    """Fetch and parse official BORME XML or PDF from boe.es (with raw caching)."""
    stem = Path(borme_id).name
    if stem.lower().endswith(".pdf"):
        stem = stem[:-4]

    # Prefer XML when available, fall back to PDF (pypdf)
    if source_url and source_url.lower().endswith(".pdf"):
        pdf_url = source_url
    else:
        pdf_url = borme_pdf_url_from_filename(f"{stem}.pdf", borme_date)

    xml_url = BORME_XML_URL.format(borme_id=stem)
    xml_path = cache_dir / f"{stem}.xml"
    try:
        xml_bytes = fetch_and_cache(
            xml_url,
            xml_path,
            accept="application/xml,text/xml",
            refresh=refresh,
        )
        return parse_borme_section_a_xml(
            xml_bytes,
            borme_id=stem,
            borme_date=borme_date,
            source_url=pdf_url,
        )
    except (HttpStatusError, ValueError) as exc:
        log.debug("BORME XML unavailable for %s (%s), trying PDF %s", stem, exc, pdf_url)

    if pdf_url.lower().endswith(".pdf"):
        pdf_path = cache_dir / f"{stem}.pdf"
        pdf_bytes = fetch_and_cache(
            pdf_url,
            pdf_path,
            accept="application/pdf",
            refresh=refresh,
        )
        return parse_borme_section_a_pdf(
            pdf_bytes,
            borme_id=stem,
            borme_date=borme_date,
            source_url=pdf_url,
        )
    return []


def _match_candidate_in_entries(
    entries: list[dict[str, Any]],
    *,
    target_hash: str,
    num_entrada: str | None = None,
    company_name_norm: str | None = None,
) -> str | None:
    """
    Search extracted BORME entries for an officer whose `borme_2024_hash` matches `target_hash`.
    Prioritizes matching `num_entrada` / `company_name_norm`, then scans all officers in the bulletin.
    """
    prioritized: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []

    for ent in entries:
        same_num = num_entrada and str(ent.get("num_entrada") or "").strip() == str(num_entrada).strip()
        same_comp = company_name_norm and ent.get("company_name_norm") == company_name_norm
        if same_num or same_comp:
            prioritized.append(ent)
        else:
            fallback.append(ent)

    for ent in prioritized + fallback:
        for off in ent.get("officers") or []:
            cand = off.get("person_name") or ""
            for variant in generate_name_variants(cand):
                if borme_2024_hash(variant) == target_hash:
                    return cand.strip()
    return None


def _resolve_canonical_person(
    loader: InvestigationLoader,
    matched_name: str,
) -> tuple[str, str]:
    """
    Reconcile a BORME-extracted `matched_name` (which may be surname-first without commas,
    e.g. 'GARCIA LOPEZ MARIA') against existing canonical `pers:norm:*` rows in `people`
    by checking rotated token permutations before minting a new `pers:norm:*` ID.
    """
    direct_id = make_person_id(name=matched_name)
    direct_row = loader.con.execute(
        "SELECT id, full_name FROM people WHERE id = ?",
        (direct_id,),
    ).fetchone()
    if direct_row is not None:
        return direct_row["id"], direct_row["full_name"] or matched_name

    # Check rotated permutations against existing canonical people (e.g. infoelectoral / officials)
    variant_norms: list[str] = []
    seen_norms: set[str] = set()
    for variant in generate_name_variants(matched_name):
        vnorm = normalize_person_name(variant)
        if vnorm and vnorm not in seen_norms:
            seen_norms.add(vnorm)
            variant_norms.append(vnorm)

    if variant_norms:
        placeholders = ",".join("?" * len(variant_norms))
        matches = loader.con.execute(
            f"""
            SELECT id, full_name, name_norm
            FROM people
            WHERE id LIKE 'pers:norm:%' AND name_norm IN ({placeholders})
            """,
            variant_norms,
        ).fetchall()
        if len(matches) == 1:
            return matches[0]["id"], matches[0]["full_name"] or matched_name
        if len(matches) > 1:
            by_norm = {m["name_norm"]: m for m in matches}
            for vn in variant_norms:
                if vn in by_norm:
                    chosen = by_norm[vn]
                    return chosen["id"], chosen["full_name"] or matched_name

    return direct_id, matched_name


def deanonymize_people(
    db_path: Path | str | None = None,
    *,
    use_boe_source: bool = True,
    use_hash_lookup: bool = True,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    De-anonymize unresolved `people` rows (`is_deanonymized = 0`, `borme_persona_hash IS NOT NULL`)
    using both `boe_pdf_xml_match` and `hash_lookup_verified`.
    """
    cache_dir = raw_dir(PIPELINE, date.today().isoformat())
    stats: dict[str, Any] = {
        "unresolved_before": 0,
        "matched_boe_pdf_xml": 0,
        "matched_hash_lookup": 0,
        "homonym_flagged": 0,
        "unresolved_after": 0,
        "errors": [],
    }

    with InvestigationLoader(db_path=db_path) as loader:
        unresolved_rows = [
            dict(r)
            for r in loader.con.execute(
                """
                SELECT id, borme_persona_hash
                FROM people
                WHERE is_deanonymized = 0
                  AND borme_persona_hash IS NOT NULL
                  AND trim(borme_persona_hash) != ''
                ORDER BY id
                """
            ).fetchall()
        ]
        stats["unresolved_before"] = len(unresolved_rows)

        # Strategy 1: Primary source match (`boe_pdf_xml_match`)
        if use_boe_source and unresolved_rows:
            doc_cache: dict[str, list[dict[str, Any]]] = {}

            for prow in unresolved_rows:
                old_id = prow["id"]
                target_hash = prow["borme_persona_hash"].strip().lower()

                role_rows = loader.con.execute(
                    """
                    SELECT cr.boe_event_id,
                           be.boe_id,
                           be.published_at,
                           be.source_url,
                           be.summary_text,
                           c.name_norm AS company_name_norm
                    FROM company_roles cr
                    JOIN companies c ON c.id = cr.company_id
                    LEFT JOIN boe_events be ON be.id = cr.boe_event_id
                    WHERE cr.person_id = ?
                      AND (be.boe_id IS NOT NULL OR be.source_url IS NOT NULL)
                    """,
                    (old_id,),
                ).fetchall()

                matched_name: str | None = None
                for rr in role_rows:
                    ev_id = rr["boe_event_id"] or ""
                    borme_id = rr["boe_id"]
                    if not borme_id and ev_id.startswith("borme:"):
                        parts = ev_id.split(":")
                        if len(parts) >= 2:
                            borme_id = parts[1]
                    if not borme_id:
                        continue

                    num_entrada: str | None = None
                    if ev_id.startswith("borme:"):
                        parts = ev_id.split(":")
                        if len(parts) >= 3 and parts[2].isdigit():
                            num_entrada = parts[2]
                    if not num_entrada and rr["summary_text"]:
                        m = re.search(r"num_entrada:(\d+)", rr["summary_text"])
                        if m:
                            num_entrada = m.group(1)

                    cache_key = f"{borme_id}|{rr['source_url'] or ''}"
                    if cache_key not in doc_cache:
                        try:
                            doc_cache[cache_key] = _extract_borme_doc_entries(
                                borme_id=borme_id,
                                borme_date=rr["published_at"],
                                source_url=rr["source_url"],
                                cache_dir=cache_dir,
                                refresh=refresh,
                            )
                        except Exception as exc:
                            doc_cache[cache_key] = []
                            stats["errors"].append(f"{borme_id}: {exc}")

                    matched_name = _match_candidate_in_entries(
                        doc_cache[cache_key],
                        target_hash=target_hash,
                        num_entrada=num_entrada,
                        company_name_norm=rr["company_name_norm"],
                    )
                    if matched_name:
                        break

                if matched_name:
                    canon_id, canon_name = _resolve_canonical_person(loader, matched_name)
                    loader.merge_person(
                        old_id,
                        canon_id,
                        full_name=canon_name,
                        deanonymized_method="boe_pdf_xml_match",
                    )
                    stats["matched_boe_pdf_xml"] += 1

        # Strategy 2: Known-name hash lookup (`hash_lookup_verified`)
        if use_hash_lookup:
            still_unresolved = [
                dict(r)
                for r in loader.con.execute(
                    """
                    SELECT id, borme_persona_hash
                    FROM people
                    WHERE is_deanonymized = 0
                      AND borme_persona_hash IS NOT NULL
                      AND trim(borme_persona_hash) != ''
                    ORDER BY id
                    """
                ).fetchall()
            ]
            if still_unresolved:
                known_names: list[str] = []
                for row in loader.con.execute(
                    "SELECT full_name FROM people WHERE full_name IS NOT NULL"
                ).fetchall():
                    known_names.append(row[0])
                for row in loader.con.execute(
                    "SELECT DISTINCT candidate_name_raw FROM electoral_candidacies WHERE candidate_name_raw IS NOT NULL"
                ).fetchall():
                    known_names.append(row[0])
                for row in loader.con.execute(
                    "SELECT DISTINCT full_name_raw FROM public_officials WHERE full_name_raw IS NOT NULL"
                ).fetchall():
                    known_names.append(row[0])

                hash_index: dict[str, dict[str, str]] = defaultdict(dict)
                for raw_name in known_names:
                    norm_key = normalize_person_name(raw_name)
                    if not norm_key:
                        continue
                    for variant in generate_name_variants(raw_name):
                        h = borme_2024_hash(variant)
                        hash_index[h].setdefault(norm_key, raw_name.strip())

                for prow in still_unresolved:
                    old_id = prow["id"]
                    target_hash = prow["borme_persona_hash"].strip().lower()
                    matches = hash_index.get(target_hash)
                    if not matches:
                        continue

                    # Pick canonical display name (prefer longest / most complete)
                    chosen_norm, chosen_name = max(
                        matches.items(),
                        key=lambda kv: (len(kv[0].split()), len(kv[1])),
                    )
                    homonym_risk = 1 if (len(matches) > 1 or len(chosen_norm.split()) <= 2) else 0
                    canon_id = make_person_id(name=chosen_name)
                    merged_id = loader.merge_person(
                        old_id,
                        canon_id,
                        full_name=chosen_name,
                        deanonymized_method="hash_lookup_verified",
                    )
                    if homonym_risk:
                        with loader.con:
                            loader.con.execute(
                                "UPDATE people SET homonym_risk = 1 WHERE id = ?",
                                (merged_id,),
                            )
                        stats["homonym_flagged"] += 1
                    stats["matched_hash_lookup"] += 1

        stats["unresolved_after"] = loader.con.execute(
            """
            SELECT count(*) FROM people
            WHERE is_deanonymized = 0 AND borme_persona_hash IS NOT NULL
            """
        ).fetchone()[0]

    return stats
