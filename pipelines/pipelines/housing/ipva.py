"""
Housing Rental Price Index (INE experimental statistic, IPVA — Índice de Precios de la Vivienda
en Alquiler, operation 432): repeat-rent index (base 2015 = 100) and annual percentage change,
yearly 2011–2024.

Published by INE from AEAT tax returns linked to Cadastre (Basque Country and Navarre are not
covered):
- 59056: Spain and autonomous communities (total, collective, single-family)
- 59058: provinces (total, collective, single-family)
- 59060: municipalities over 10,000 inhabitants (total only; "Resto <provincia>" aggregates excluded)
- 59061: districts of provincial capitals (total only)

Every level is kept as published (`origin = "published"`).

    python pipelines/housing/ipva.py [--refresh]
"""

import argparse
import json
import logging
from datetime import date, datetime, timezone

import pandas as pd

from common import ine
from common.download import sha256
from common.paths import output_dir, raw_dir
from common.rollup import entity_ids, write_levels

log = logging.getLogger(__name__)

PIPELINE = "housing"
DATASET = "rent_index_ipva"
OPERATION_URL = "https://www.ine.es/experimental/ipva/experimental_precios_vivienda_alquiler.htm"

TABLES = {
    "ccaa": 59056,
    "province": 59058,
    "municipality": 59060,
    "census_district": 59061,
}

HOUSING_TYPES = {
    "Total": "total",
    "Vivienda colectiva": "collective",
    "Vivienda unifamiliar": "single_family",
}

MEASURES = {
    "Índice": "index",
    "Variación anual": "annual_change",
}


def parse_ccaa_and_country(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Splits table 59056 into country (Spain) and autonomous_community frames."""
    ccaa_codes = ine.codes(df["Comunidades y Ciudades Autónomas"])
    base = pd.DataFrame(
        {
            "period": df["Periodo"].astype(int),
            "housing_type": df["Tipo de edificación"].map(HOUSING_TYPES),
            "ipva_measure": df["Tipo de dato"].map(MEASURES),
            "value": ine.values(df["Total"]),
        }
    )
    if base["housing_type"].isna().any() or base["ipva_measure"].isna().any():
        raise ValueError("59056: unmapped housing_type or ipva_measure")

    country = base[ccaa_codes == ""].copy()
    country["code"] = "es"
    ccaa = base[ccaa_codes != ""].copy()
    ccaa["code"] = ccaa_codes[ccaa_codes != ""].values
    if not ccaa["code"].str.fullmatch(r"\d{2}").all():
        raise ValueError("59056: unexpected CCAA codes")
    return country[country["value"].notna()], ccaa[ccaa["value"].notna()]


def parse_provinces(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Parses table 59058 into (province frame, Total Nacional frame for cross-checking)."""
    prov_codes = ine.codes(df["Provincias"])
    base = pd.DataFrame(
        {
            "period": df["Periodo"].astype(int),
            "housing_type": df["Tipo de edificación"].map(HOUSING_TYPES),
            "ipva_measure": df["Tipo de dato"].map(MEASURES),
            "value": ine.values(df["Total"]),
        }
    )
    if base["housing_type"].isna().any() or base["ipva_measure"].isna().any():
        raise ValueError("59058: unmapped housing_type or ipva_measure")

    national = base[prov_codes == ""].copy()
    national["code"] = "es"
    provs = base[prov_codes != ""].copy()
    provs["code"] = prov_codes[prov_codes != ""].values
    if not provs["code"].str.fullmatch(r"\d{2}").all():
        raise ValueError("59058: unexpected province codes")
    return provs[provs["value"].notna()], national[national["value"].notna()]


def parse_municipalities(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Parses table 59060 into (municipality >10k frame, Total Nacional frame); excludes 'Resto <prov>' rows."""
    mun_codes = ine.codes(df["Municipio"])
    base = pd.DataFrame(
        {
            "period": df["Periodo"].astype(int),
            "housing_type": "total",
            "ipva_measure": df["Tipo de dato"].map(MEASURES),
            "value": ine.values(df["Total"]),
        }
    )
    if base["ipva_measure"].isna().any():
        raise ValueError("59060: unmapped ipva_measure")

    is_national = df["Municipio"] == "Total Nacional"
    is_mun = mun_codes.str.fullmatch(r"\d{5}")
    national = base[is_national].copy()
    national["code"] = "es"
    muns = base[is_mun].copy()
    muns["code"] = mun_codes[is_mun].values
    return muns[muns["value"].notna()], national[national["value"].notna()]


def parse_districts(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Parses table 59061 into (capital census_district frame, Total Nacional frame)."""
    dist_codes = ine.codes(df["Distritos"])
    base = pd.DataFrame(
        {
            "period": df["Periodo"].astype(int),
            "housing_type": "total",
            "ipva_measure": df["Tipo de dato"].map(MEASURES),
            "value": ine.values(df["Total"]),
        }
    )
    if base["ipva_measure"].isna().any():
        raise ValueError("59061: unmapped ipva_measure")

    national = base[dist_codes == ""].copy()
    national["code"] = "es"
    dists = base[dist_codes != ""].copy()
    dists["code"] = dist_codes[dist_codes != ""].values
    if not dists["code"].str.fullmatch(r"\d{7}").all():
        raise ValueError("59061: unexpected district codes")
    return dists[dists["value"].notna()], national[national["value"].notna()]


def check_national_match(reference: pd.DataFrame, other: pd.DataFrame, label: str) -> dict:
    """Checks that Total Nacional values match across INE tables."""
    keys = ["code", "period", "housing_type", "ipva_measure"]
    merged = reference[[*keys, "value"]].merge(other[[*keys, "value"]], on=keys, suffixes=("_ref", "_other"))
    diff = (merged["value_ref"] - merged["value_other"]).abs()
    return {
        "level": f"country_vs_{label}",
        "compared": int(len(merged)),
        "mismatches": int((diff > 1e-6).sum()),
        "max_difference": float(diff.max()) if len(merged) else 0.0,
    }


def finalize(frame: pd.DataFrame, level: str) -> pd.DataFrame:
    out = frame[["code", "period", "housing_type", "ipva_measure", "value"]].copy()
    out.insert(0, "entity_id", entity_ids(out["code"], level))
    out["origin"] = "published"
    if out.duplicated(["entity_id", "period", "housing_type", "ipva_measure"]).any():
        raise ValueError(f"{level}: duplicate rows found")
    return out.sort_values(["entity_id", "period", "housing_type", "ipva_measure"], ignore_index=True)


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw = raw_dir(PIPELINE, retrieved)
    paths = {
        key: ine.fetch_table(table_id, raw / f"ipva_{table_id}.csv", refresh)
        for key, table_id in TABLES.items()
    }

    country, ccaa = parse_ccaa_and_country(ine.read_table(paths["ccaa"]))
    provinces, nat_prov = parse_provinces(ine.read_table(paths["province"]))
    municipalities, nat_mun = parse_municipalities(ine.read_table(paths["municipality"]))
    districts, nat_dist = parse_districts(ine.read_table(paths["census_district"]))

    checks = [
        check_national_match(country, nat_prov, "59058"),
        check_national_match(country, nat_mun, "59060"),
        check_national_match(country, nat_dist, "59061"),
    ]
    if any(c["mismatches"] for c in checks):
        raise ValueError(f"Total Nacional mismatch across IPVA tables: {checks}")

    frames = {
        "census_district": finalize(districts, "census_district"),
        "municipality": finalize(municipalities, "municipality"),
        "province": finalize(provinces, "province"),
        "autonomous_community": finalize(ccaa, "autonomous_community"),
        "country": finalize(country, "country"),
    }

    periods = sorted({int(p) for f in frames.values() for p in f["period"].unique()})
    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)
    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "page": OPERATION_URL,
            "url": ine.CSV_URL,
            "tables": list(TABLES.values()),
            "note": "INE experimental statistic (op. 432). Basque Country and Navarre excluded; municipalities >10k and provincial-capital districts have total housing type only.",
        },
        "raw": {p.name: sha256(p) for p in paths.values()},
        "periods": periods,
        "rows_by_level": rows,
        "entities_by_level": {level: int(f["entity_id"].nunique()) for level, f in frames.items()},
        "checks": checks,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Housing rental price index IPVA (INE experimental), districts to Spain.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
