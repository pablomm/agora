"""SQLite connection, schema initialization, source seeding, and territorial sync."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable

import pyarrow.parquet as pq

from .config import (
    DEFAULT_SOURCES,
    get_catalog_db_path,
    get_investigation_db_path,
    get_territorial_parquet_path,
)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

TERRITORY_LEVEL_ORDER: tuple[str, ...] = (
    "country",
    "autonomous_community",
    "province",
    "municipality",
    "census_district",
    "census_section",
)

# Exact 1:1 mainland/single-unit province -> NUTS3 mapping (multi-island provinces 07, 35, 38 omitted
# because NUTS3 is island-level there; see pipelines/common/normalize.py for NUTS3 -> province).
PROVINCE_TO_NUTS3: dict[str, str] = {
    "01": "ES211", "02": "ES421", "03": "ES521", "04": "ES611", "05": "ES411",
    "06": "ES431", "08": "ES511", "09": "ES412", "10": "ES432", "11": "ES612",
    "12": "ES522", "13": "ES422", "14": "ES613", "15": "ES111", "16": "ES423",
    "17": "ES512", "18": "ES614", "19": "ES424", "20": "ES212", "21": "ES615",
    "22": "ES241", "23": "ES616", "24": "ES413", "25": "ES513", "26": "ES230",
    "27": "ES112", "28": "ES300", "29": "ES617", "30": "ES620", "31": "ES220",
    "32": "ES113", "33": "ES120", "34": "ES414", "36": "ES114", "37": "ES415",
    "39": "ES130", "40": "ES416", "41": "ES618", "42": "ES417", "43": "ES514",
    "44": "ES242", "45": "ES425", "46": "ES523", "47": "ES418", "48": "ES213",
    "49": "ES419", "50": "ES243", "51": "ES630", "52": "ES640",
}

CCAA_TO_NUTS2: dict[str, str] = {
    "01": "ES61", "02": "ES24", "03": "ES12", "04": "ES53", "05": "ES70",
    "06": "ES13", "07": "ES41", "08": "ES42", "09": "ES51", "10": "ES52",
    "11": "ES43", "12": "ES11", "13": "ES30", "14": "ES62", "15": "ES22",
    "16": "ES21", "17": "ES23", "18": "ES63", "19": "ES64",
}


def connect(
    readonly: bool = False,
    db_path: Path | str | None = None,
) -> sqlite3.Connection:
    """Open a connection to investigation.sqlite with strict PRAGMAs."""
    path = Path(db_path) if db_path is not None else get_investigation_db_path()
    if readonly:
        if not path.exists():
            raise FileNotFoundError(f"Investigation database not found: {path}")
        con = sqlite3.connect(
            f"file:{path}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        con.execute("PRAGMA foreign_keys = ON")
        return con

    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = NORMAL")
    return con


def seed_default_sources(con: sqlite3.Connection) -> int:
    """Idempotently seed all configured data sources into `sources`."""
    existing_territories = {
        row[0] for row in con.execute("SELECT id FROM territories").fetchall()
    }
    rows = []
    for src in DEFAULT_SOURCES:
        territory_id: str | None = None
        if src["ccaa_code"]:
            candidate = f"es:ine:ccaa:{src['ccaa_code']}"
            if candidate in existing_territories:
                territory_id = candidate
        elif src["scope"] == "state" and "es:country:es" in existing_territories:
            territory_id = "es:country:es"

        rows.append(
            (
                src["id"],
                src["name"],
                src["domain"],
                src["scope"],
                src["ccaa_code"],
                territory_id,
                src["portal_url"],
                src["api_url"],
                src["license"],
                src["coverage_status"],
                src["coverage_notes"],
            )
        )

    with con:
        con.executemany(
            """
            INSERT INTO sources (
                id, name, domain, scope, ccaa_code, territory_id,
                portal_url, api_url, license, coverage_status, coverage_notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                domain = excluded.domain,
                scope = excluded.scope,
                ccaa_code = excluded.ccaa_code,
                territory_id = COALESCE(excluded.territory_id, sources.territory_id),
                portal_url = excluded.portal_url,
                api_url = excluded.api_url,
                license = excluded.license,
                coverage_notes = excluded.coverage_notes
            """,
            rows,
        )
    return len(rows)


def _derive_codes_from_parquet_row(row: dict) -> tuple[str | None, str | None, str | None]:
    level = row["level"]
    code = row["code"]
    ccaa_id = row.get("autonomous_community_id")
    prov_id = row.get("province_id")

    ccaa_code: str | None = None
    if level == "autonomous_community":
        ccaa_code = code
    elif ccaa_id and ccaa_id.startswith("es:ine:ccaa:"):
        ccaa_code = ccaa_id.split(":")[-1]

    province_code: str | None = None
    if level == "province":
        province_code = code
    elif prov_id and prov_id.startswith("es:ine:prov:"):
        province_code = prov_id.split(":")[-1]
    elif level in ("municipality", "census_district", "census_section") and code and len(code) >= 2:
        province_code = code[:2]

    nuts_code: str | None = None
    if level == "country":
        nuts_code = "ES"
    elif level == "autonomous_community" and ccaa_code:
        nuts_code = CCAA_TO_NUTS2.get(ccaa_code)
    elif level == "province" and province_code:
        nuts_code = PROVINCE_TO_NUTS3.get(province_code)

    return ccaa_code, province_code, nuts_code


def _load_territories_from_parquet(parquet_path: Path) -> list[tuple]:
    table = pq.read_table(
        parquet_path,
        columns=["id", "level", "code", "name", "parent_id", "province_id", "autonomous_community_id"],
    )
    by_level: dict[str, list[tuple]] = {lvl: [] for lvl in TERRITORY_LEVEL_ORDER}
    extra: list[tuple] = []

    for row in table.to_pylist():
        ccaa_code, province_code, nuts_code = _derive_codes_from_parquet_row(row)
        rec = (
            row["id"],
            row["level"],
            row["code"],
            row["name"],
            row["parent_id"],
            ccaa_code,
            province_code,
            nuts_code,
        )
        if row["level"] in by_level:
            by_level[row["level"]].append(rec)
        else:
            extra.append(rec)

    ordered: list[tuple] = []
    for lvl in TERRITORY_LEVEL_ORDER:
        ordered.extend(by_level[lvl])
    ordered.extend(extra)
    return ordered


def _load_territories_from_catalog(catalog_db_path: Path) -> list[tuple]:
    cat_con = sqlite3.connect(f"file:{catalog_db_path}?mode=ro", uri=True)
    try:
        rows = cat_con.execute(
            "SELECT id, level, code, name, parent_id FROM entities"
        ).fetchall()
    finally:
        cat_con.close()

    by_id = {r[0]: r for r in rows}

    def resolve_ancestors(eid: str) -> tuple[str | None, str | None]:
        ccaa_code: str | None = None
        province_code: str | None = None
        cur_id: str | None = eid
        seen = set()
        while cur_id and cur_id in by_id and cur_id not in seen:
            seen.add(cur_id)
            _, lvl, code, _, parent_id = by_id[cur_id]
            if lvl == "autonomous_community" and ccaa_code is None:
                ccaa_code = code
            elif lvl == "province" and province_code is None:
                province_code = code
            cur_id = parent_id
        return ccaa_code, province_code

    by_level: dict[str, list[tuple]] = {lvl: [] for lvl in TERRITORY_LEVEL_ORDER}
    extra: list[tuple] = []
    for eid, lvl, code, name, parent_id in rows:
        ccaa_code, province_code = resolve_ancestors(eid)
        if province_code is None and lvl in ("municipality", "census_district", "census_section") and len(code) >= 2:
            province_code = code[:2]
        nuts_code: str | None = None
        if lvl == "country":
            nuts_code = "ES"
        elif lvl == "autonomous_community" and ccaa_code:
            nuts_code = CCAA_TO_NUTS2.get(ccaa_code)
        elif lvl == "province" and province_code:
            nuts_code = PROVINCE_TO_NUTS3.get(province_code)

        rec = (eid, lvl, code, name, parent_id, ccaa_code, province_code, nuts_code)
        if lvl in by_level:
            by_level[lvl].append(rec)
        else:
            extra.append(rec)

    ordered: list[tuple] = []
    for lvl in TERRITORY_LEVEL_ORDER:
        ordered.extend(by_level[lvl])
    ordered.extend(extra)
    return ordered


def sync_territories(
    con: sqlite3.Connection,
    parquet_path: Path | str | None = None,
    catalog_db_path: Path | str | None = None,
) -> int:
    """
    Sync Agora's territorial hierarchy top-down (`country` -> `census_section`)
    so `territories.parent_id` self-FK holds cleanly under strict FKs.
    """
    p_path = Path(parquet_path) if parquet_path is not None else get_territorial_parquet_path()
    c_path = Path(catalog_db_path) if catalog_db_path is not None else get_catalog_db_path()

    if parquet_path is not None:
        if not p_path.exists():
            raise FileNotFoundError(f"Territorial parquet not found: {p_path}")
        ordered_rows = _load_territories_from_parquet(p_path)
    elif catalog_db_path is not None:
        if not c_path.exists():
            raise FileNotFoundError(f"Catalog database not found: {c_path}")
        ordered_rows = _load_territories_from_catalog(c_path)
    elif p_path.exists():
        ordered_rows = _load_territories_from_parquet(p_path)
    elif c_path.exists():
        ordered_rows = _load_territories_from_catalog(c_path)
    else:
        raise FileNotFoundError(
            f"Neither territorial parquet ({p_path}) nor catalog DB ({c_path}) exists"
        )

    with con:
        con.executemany(
            """
            INSERT INTO territories (
                id, level, code, name, parent_id, ccaa_code, province_code, nuts_code
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                level = excluded.level,
                code = excluded.code,
                name = excluded.name,
                parent_id = excluded.parent_id,
                ccaa_code = excluded.ccaa_code,
                province_code = excluded.province_code,
                nuts_code = excluded.nuts_code
            """,
            ordered_rows,
        )
        # Backfill sources.territory_id now that territories are populated
        con.execute(
            """
            UPDATE sources
            SET territory_id = 'es:ine:ccaa:' || ccaa_code
            WHERE territory_id IS NULL
              AND ccaa_code IS NOT NULL
              AND EXISTS (SELECT 1 FROM territories t WHERE t.id = 'es:ine:ccaa:' || sources.ccaa_code)
            """
        )
        con.execute(
            """
            UPDATE sources
            SET territory_id = 'es:country:es'
            WHERE territory_id IS NULL
              AND scope = 'state'
              AND EXISTS (SELECT 1 FROM territories t WHERE t.id = 'es:country:es')
            """
        )
    return len(ordered_rows)


def init_db(
    db_path: Path | str | None = None,
    *,
    seed_sources: bool = True,
    sync_territories_data: bool = True,
    parquet_path: Path | str | None = None,
    catalog_db_path: Path | str | None = None,
) -> Path:
    """Create/upgrade investigation.sqlite schema, seed sources, and optionally sync territories."""
    path = Path(db_path) if db_path is not None else get_investigation_db_path()
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    con = connect(readonly=False, db_path=path)
    try:
        con.executescript(schema_sql)
        con.execute("PRAGMA foreign_keys = ON")
        if seed_sources:
            seed_default_sources(con)
        if sync_territories_data:
            sync_territories(con, parquet_path=parquet_path, catalog_db_path=catalog_db_path)
    finally:
        con.close()
    return path
