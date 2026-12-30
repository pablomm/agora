"""
Active companies by municipality and main activity under CNAE-2025 (INE, Directorio Central de
Empresas, DIRCE), 2026 edition, with provinces, autonomous communities and Spain.

Table 82329 ("Empresas por municipio y actividad principal CNAE-2025") publishes every level with
the same structure as legacy DIRCE table 4721 (CNAE-2009):

- every municipality's total, hiding small ones (".", statistical secrecy, <4 companies);
- four top-level activity groups for ~3,150 municipalities and six service sub-groups for ~1,325;
- every group for provinces and Spain.

Hidden municipal totals take their province's remainder beyond its published municipalities, shared
out by official population (latest available year, capped at 3). Hidden groups of a municipality
with a breakdown take its parent's remainder shared out by the province's mix. Autonomous
communities are summed from provinces.

    python pipelines/business_dynamics/dirce_2025.py [--refresh]
"""

import argparse
import json
import logging
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from common import codelists, ine
from common.download import sha256
from common.imputation import share_out
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import ccaa_by_province, check_against, entity_ids, parent_codes, write_levels

log = logging.getLogger(__name__)

PIPELINE = "business_dynamics"
DATASET = "companies_cnae2025"
TABLE = 82329

ACTIVITY_2025 = {
    "Total": "total",
    "Industria": "industry",
    "Construcción": "construction",
    "Comercio, transporte y hostelería": "trade_transport_hospitality",
    "Total servicios": "other_services",
    "Información y comunicaciones": "information_communication",
    "Actividades financieras y de seguros": "finance_insurance",
    "Actividades inmobiliarias": "real_estate",
    "Actividades profesionales y técnicas": "professional_technical",
    "Educación, sanidad y servicios sociales": "education_health_social",
    "Otros servicios personales": "other_personal_services",
}

BREAKDOWNS = {
    "total": ["industry", "construction", "trade_transport_hospitality", "other_services"],
    "other_services": [
        "information_communication",
        "finance_insurance",
        "real_estate",
        "professional_technical",
        "education_health_social",
        "other_personal_services",
    ],
}

HIDDEN = "."
HIDDEN_TOTAL_MAX = 3
BEYOND = "INE's province total is more than its published municipalities plus what the hidden ones can hold (3 each)"


def read(raw, refresh: bool) -> pd.DataFrame:
    """Every cell: level, code, period, activity_group_2025, value, hidden (empty cells left out)."""
    data = ine.read_table(ine.fetch_table(TABLE, raw / f"{TABLE}.csv", refresh))
    frame = pd.DataFrame(
        {
            "level": "country",
            "code": "es",
            "period": data["Periodo"].astype(int),
            "activity_group_2025": codelists.mapped(data["Grupos CNAE"], ACTIVITY_2025, "activity_group_2025"),
            "value": ine.values(data["Total"]),
            "hidden": data["Total"] == HIDDEN,
        }
    )
    for level, column in (("province", "Provincias"), ("municipality", "Municipios")):
        codes = ine.codes(data[column])
        mask = codes != ""
        frame.loc[mask, "code"] = codes[mask]
        frame.loc[mask, "level"] = level
    if not frame.loc[frame["level"] == "municipality", "code"].str.fullmatch(r"\d{5}").all():
        raise ValueError("Municipal codes that aren't five digits")
    if frame.loc[frame["level"] != "municipality", "hidden"].any() or frame.loc[frame["level"] != "municipality", "value"].isna().any():
        raise ValueError("Provinces or Spain with hidden or empty cells")
    if frame.loc[~frame["hidden"] & (data["Total"] != ""), "value"].isna().any():
        raise ValueError("Cells that are neither numbers, '.' nor empty")
    return frame[frame["hidden"] | frame["value"].notna()].reset_index(drop=True)


def population_weights(periods: list[int]) -> pd.Series:
    """Official municipal population by (code, period), falling back to latest published year for newer DIRCE years."""
    population = pd.read_parquet(DATA_DIR / "processed/population/population_official/municipality.parquet")
    population = population[population["sex"] == "total"]
    latest = int(population["period"].max())
    parts = []
    for period in periods:
        source_year = min(period, latest)
        sub = population[population["period"] == source_year][["code", "value"]].copy()
        sub["period"] = period
        sub["activity_group_2025"] = "total"
        parts.append(sub)
    return pd.concat(parts, ignore_index=True).set_index(["code", "period", "activity_group_2025"])["value"]


def capped_shares(total: float, weights: np.ndarray, cap: int) -> np.ndarray:
    """Integers adding up to `total` (at most `cap` each) in proportion to `weights`."""
    weights = weights if weights.sum() > 0 else np.ones(len(weights))
    total = min(round(total), cap * len(weights))
    shares = np.zeros(len(weights))
    free = np.ones(len(weights), dtype=bool)
    while free.any():
        left = total - shares.sum()
        exact = left * np.where(free, weights, 0) / weights[free].sum() if weights[free].sum() > 0 else left * free / free.sum()
        over = free & (shares + exact > cap)
        if not over.any():
            shares += exact
            break
        shares[over] = cap
        free &= ~over
    values = np.floor(shares + 1e-9)
    values[np.argsort(values - shares)[: int(total - values.sum())]] += 1
    return values


def impute_totals(municipal: pd.DataFrame, provinces: pd.DataFrame) -> tuple[pd.Series, dict]:
    totals = municipal[municipal["activity_group_2025"] == "total"].assign(province=lambda f: f["code"].str[:2])
    published = totals[~totals["hidden"]].groupby(["province", "period"])["value"].sum()
    province_totals = (
        provinces[provinces["activity_group_2025"] == "total"]
        .set_index(["code", "period"])["value"]
        .rename_axis(["province", "period"])
    )
    residual = province_totals - published.reindex(province_totals.index, fill_value=0)
    if (residual < 0).any():
        raise ValueError(f"Municipalities with more companies than their province: {residual[residual < 0].to_dict()}")
    hidden = totals[totals["hidden"]]
    weights = (
        population_weights(sorted(int(p) for p in municipal["period"].unique()))
        .reindex(pd.MultiIndex.from_frame(hidden[["code", "period", "activity_group_2025"]]))
        .fillna(0)
        .to_numpy()
    )
    values = pd.Series(0.0, index=hidden.index)
    for key, rows in hidden.groupby(["province", "period"]).groups.items():
        values[rows] = capped_shares(residual[key], weights[hidden.index.get_indexer(rows)], HIDDEN_TOTAL_MAX)
    held = values.groupby([hidden["province"], hidden["period"]]).sum().reindex(residual.index, fill_value=0)
    beyond = (residual - held)[lambda left: left > 0]
    return values, {key: float(left) for key, left in beyond.items()}


def impute_groups(municipal: pd.DataFrame, provinces: pd.DataFrame, parent: str) -> pd.Series:
    groups = BREAKDOWNS[parent]
    cells = municipal[municipal["activity_group_2025"].isin(groups)]
    hidden = cells[cells["hidden"]].assign(municipality=lambda f: f["code"])
    if hidden.empty:
        return pd.Series(dtype=float)
    parents = municipal[municipal["activity_group_2025"] == parent].set_index(["code", "period"])["value"]
    published = cells[~cells["hidden"]].groupby(["code", "period"])["value"].sum()
    with_hidden = hidden[["code", "period"]].drop_duplicates().set_index(["code", "period"]).index
    residual = (parents.reindex(with_hidden) - published.reindex(with_hidden, fill_value=0)).rename("residual")
    residual = residual.rename_axis(["municipality", "period"]).reset_index()
    province = provinces.set_index(["code", "period", "activity_group_2025"])["value"]
    keys = pd.MultiIndex.from_arrays([hidden["code"].str[:2], hidden["period"], hidden["activity_group_2025"]])
    weights = pd.Series(
        province.reindex(keys).to_numpy(),
        index=pd.MultiIndex.from_frame(hidden[["code", "period", "activity_group_2025"]]),
    )
    return share_out(residual, hidden, weights, "municipality", [], by="activity_group_2025")


def summed(child: pd.DataFrame, level: str, ccaa: pd.Series) -> pd.DataFrame:
    return (
        child.assign(code=parent_codes(child["code"], level, ccaa))
        .groupby(["code", "period", "activity_group_2025"], as_index=False)["value"]
        .sum()
    )


def check_breakdowns(frame: pd.DataFrame, level: str) -> dict:
    wide = frame.pivot_table(index=["code", "period"], columns="activity_group_2025", values="value")
    result = {"level": level}
    for parent, groups in BREAKDOWNS.items():
        rows = wide[groups].notna().any(axis=1)
        diff = (wide.loc[rows, groups].sum(axis=1) - wide.loc[rows, parent]).abs()
        result[parent] = {
            "units": int(rows.sum()),
            "mismatches": int((diff > 0).sum()),
            "max_difference": float(diff.max()) if rows.any() else 0.0,
        }
    log.info("Check breakdowns of %s: %s", level, result)
    return result


def run(refresh: bool) -> None:
    raw = raw_dir(PIPELINE, date.today().isoformat())
    cells = read(raw, refresh)
    levels = {level: frame.drop(columns="level").reset_index(drop=True) for level, frame in cells.groupby("level")}
    municipal, provinces = levels["municipality"], levels["province"]

    hidden_totals = municipal["hidden"] & (municipal["activity_group_2025"] == "total")
    hidden_groups = municipal["hidden"] & ~hidden_totals
    values, beyond = impute_totals(municipal, provinces)
    municipal.loc[values.index, "value"] = values
    for parent in BREAKDOWNS:
        imputed = impute_groups(municipal, provinces, parent)
        municipal.loc[imputed.index, "value"] = imputed
    if municipal["value"].isna().any():
        raise ValueError("Municipal cells left without a value")
    imputation = {
        "hidden_totals": int(hidden_totals.sum()),
        "hidden_groups": int(hidden_groups.sum()),
        "by_period": municipal[municipal["hidden"]].groupby("period").size().to_dict(),
        "province_beyond_municipalities": {f"{province} {period}": left for (province, period), left in beyond.items()},
    }
    log.info("Imputed: %s", imputation)

    ccaa = ccaa_by_province()
    communities = summed(provinces, "autonomous_community", ccaa)
    totals = municipal[municipal["activity_group_2025"] == "total"]
    checks = [
        check_against(provinces, summed(totals, "province", ccaa), "province", ["activity_group_2025"], {key: BEYOND for key in beyond}),
        check_against(levels["country"], summed(provinces, "country", ccaa), "country", ["activity_group_2025"]),
    ]
    breakdowns = [
        check_breakdowns(frame, level)
        for level, frame in (("municipality", municipal), ("province", provinces), ("country", levels["country"]))
    ]
    if any(check["mismatches"] for check in checks) or any(
        check[parent]["mismatches"] for check in breakdowns for parent in BREAKDOWNS
    ):
        raise ValueError(f"Values that don't add up: {checks + breakdowns}")

    frames = {}
    for level, frame, origin in (
        ("municipality", municipal, municipal["hidden"].map({True: "imputed", False: "published"})),
        ("province", provinces, "published"),
        ("autonomous_community", communities, "aggregated"),
        ("country", levels["country"], "published"),
    ):
        out = frame[["code", "period", "activity_group_2025", "value"]].copy()
        out.insert(0, "entity_id", entity_ids(out["code"], level))
        out["origin"] = origin
        frames[level] = out.sort_values(["entity_id", "period", "activity_group_2025"], ignore_index=True)

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)
    metadata = {
        "dataset": DATASET,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {"table": TABLE, "url": ine.CSV_URL},
        "raw": {"path": str(raw / f"{TABLE}.csv"), "sha256": sha256(raw / f"{TABLE}.csv")},
        "periods": [int(cells["period"].min()), int(cells["period"].max())],
        "rows_by_level": rows,
        "imputation": imputation,
        "checks": checks + breakdowns,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Active companies (DIRCE, CNAE-2025) by municipality and activity, with provinces, communities and Spain.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
