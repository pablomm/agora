"""
Eurostat GISCO LAU–NUTS territorial indicators for Spain (2025 edition): degree of urbanisation
(DEGURBA), coastal classification, Functional Urban Area (FUA) membership, Urban Audit city
membership, and total municipal surface area (km²).

All five indicators are published at municipality level (8,132 municipalities, validated 1-to-1
against IGN's current cartography). The additive surface area (`area_km2`) is additionally rolled
up to provinces, autonomous communities and Spain.

    python pipelines/territory_indicators/eurostat_lau.py [--refresh]
"""

import argparse
import json
import logging
from datetime import date, datetime, timezone

import pandas as pd

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import entity_ids, rollup, write_levels

log = logging.getLogger(__name__)

PIPELINE = "territory_indicators"
DATASET = "eurostat_lau"
PERIOD = 2025
SOURCE_URL = "https://ec.europa.eu/eurostat/documents/345175/501971/EU-27-LAU-2025-NUTS-2024.xlsx"
RAW_FILENAME = "EU-27-LAU-2025-NUTS-2024.xlsx"
SHEET_NAME = "ES"


def load_expected_municipalities() -> set[str]:
    muns = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code"])
    return set(muns["ine_code"])


def parse_eurostat_es(path) -> tuple[pd.DataFrame, dict]:
    """Reads sheet ES of Eurostat's LAU–NUTS workbook and returns a municipality-level long frame."""
    raw_df = pd.read_excel(path, sheet_name=SHEET_NAME, dtype=str, engine="calamine")
    raw_df["code"] = raw_df["LAU CODE"].str.strip().str.zfill(5)

    if raw_df["code"].duplicated().any():
        raise ValueError(f"Duplicate LAU codes in {path.name}")

    expected = load_expected_municipalities()
    found = set(raw_df["code"])
    missing = sorted(expected - found)
    extra = sorted(found - expected)
    if missing or extra:
        raise ValueError(f"LAU code mismatch against municipalities.parquet: missing={missing[:10]}, extra={extra[:10]}")

    degurba = pd.to_numeric(raw_df["DEGURBA"], errors="raise")
    if not set(degurba.unique()) <= {1, 2, 3}:
        raise ValueError(f"Unexpected DEGURBA values: {sorted(degurba.unique())}")

    coastal = pd.to_numeric(raw_df["COASTAL AREA"], errors="raise")
    if not set(coastal.unique()) <= {0, 1}:
        raise ValueError(f"Unexpected COASTAL AREA values: {sorted(coastal.unique())}")

    # Use FUA ID / CITY ID (non-empty) rather than names: Eurostat's 2025 sheet has one stray
    # FUA_NAME ("Cocep") on 03045 (Bolulla) with an empty FUA ID.
    in_fua = raw_df["FUA ID"].fillna("").str.strip().ne("").astype(float)
    in_city = raw_df["CITY ID"].fillna("").str.strip().ne("").astype(float)

    area_m2 = pd.to_numeric(raw_df["TOTAL AREA (m2)"], errors="raise")
    if area_m2.isna().any() or (area_m2 <= 0).any():
        raise ValueError("Invalid or missing TOTAL AREA (m2) values")
    area_km2 = (area_m2 / 1e6).round(4)

    wide = pd.DataFrame(
        {
            "code": raw_df["code"],
            "degurba": degurba.astype(float),
            "coastal": coastal.astype(float),
            "in_fua": in_fua,
            "in_city": in_city,
            "area_km2": area_km2,
        }
    )

    long = wide.melt(
        id_vars="code",
        value_vars=["degurba", "coastal", "in_fua", "in_city", "area_km2"],
        var_name="territory_indicator",
        value_name="value",
    )
    long["period"] = PERIOD

    summary = {
        "municipalities": int(len(wide)),
        "source_period_column": sorted(raw_df["PERIOD"].dropna().unique().tolist()),
        "degurba_counts": {str(int(k)): int(v) for k, v in degurba.value_counts().sort_index().items()},
        "coastal_municipalities": int(coastal.sum()),
        "fua_municipalities": int(in_fua.sum()),
        "city_municipalities": int(in_city.sum()),
        "total_area_km2": round(float(area_km2.sum()), 4),
    }
    return long, summary


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw_folder = raw_dir(PIPELINE, retrieved)
    raw_path = raw_folder / RAW_FILENAME
    if refresh or not raw_path.exists():
        download(SOURCE_URL, raw_path)

    long, summary = parse_eurostat_es(raw_path)

    # Municipality level keeps all 5 indicators as published.
    mun = long[["code", "period", "territory_indicator", "value"]].copy()
    mun.insert(0, "entity_id", entity_ids(mun["code"], "municipality"))
    mun["origin"] = "published"
    mun = mun.sort_values(["entity_id", "period", "territory_indicator"], ignore_index=True)

    # Roll up only the additive indicator (area_km2) to province, autonomous_community, country.
    area_base = long[long["territory_indicator"] == "area_km2"][["code", "period", "territory_indicator", "value"]]
    rolled = rollup(area_base, base_level="municipality", dimensions=["territory_indicator"])
    frames = {"municipality": mun}
    for level in ("province", "autonomous_community", "country"):
        frame = rolled[level].copy()
        frame["value"] = frame["value"].round(4)
        frames[level] = frame

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)
    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "kind": "eurostat_lau",
            "url": SOURCE_URL,
            "sheet": SHEET_NAME,
        },
        "raw": {
            "path": str(raw_path),
            "bytes": raw_path.stat().st_size,
            "sha256": sha256(raw_path),
        },
        "periods": [PERIOD],
        "rows_by_level": rows,
        "summary": summary,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s: %s (summary: %s)", out, rows, summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Eurostat GISCO LAU-NUTS territorial indicators for Spain.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
