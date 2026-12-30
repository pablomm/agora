"""
Quarterly business demography indicators (INE experimental statistic CODEM, op. 426) by
municipality and Spain, for employer legal units and self-employed workers.

Two Tempus3 tables publish identical quarterly rate structures (birth rate, death rate and net
growth rate, in %) for every municipality and Spain:

- 82132: Unidades legales empleadoras (`employers`)
- 82139: Trabajadores autónomos (`self_employed`)

Quarters are stored as `YYYYMM` integers corresponding to the quarter's closing month
(`2026T1 → 202603`, `2026T2 → 202606`, `2026T3 → 202609`, `2026T4 → 202612`) so Agora's monthly
period formatter handles them cleanly. Cells marked ".." (not computable, e.g. municipalities
without active units in that collective) are omitted without imputation.

    python pipelines/business_dynamics/codem.py [--refresh]
"""

import argparse
import json
import logging
import re
from datetime import date, datetime, timezone

import pandas as pd

from common import codelists, ine
from common.download import sha256
from common.paths import output_dir, raw_dir
from common.rollup import entity_ids, write_levels

log = logging.getLogger(__name__)

PIPELINE = "business_dynamics"
DATASET = "business_demography_codem"

TABLES = {
    "employers": 82132,
    "self_employed": 82139,
}

CODEM_RATE = {
    "Tasa Neta de Crecimiento": "net_growth_rate",
    "Tasa de Altas": "birth_rate",
    "Tasa de Bajas": "death_rate",
}

QUARTER_MONTH = {"1": "03", "2": "06", "3": "09", "4": "12"}
MISSING = {"", ".."}


def parse_quarter(series: pd.Series) -> pd.Series:
    """Map INE quarterly labels (`2026T1`) to closing-month integers (`202603`)."""
    def convert(label: str) -> int:
        match = re.fullmatch(r"(\d{4})T([1-4])", label.strip())
        if not match:
            raise ValueError(f"Unexpected CODEM quarter label: {label!r}")
        return int(f"{match[1]}{QUARTER_MONTH[match[2]]}")

    return series.map(convert)


def read_one(raw, collective: str, table: int, refresh: bool) -> pd.DataFrame:
    path = ine.fetch_table(table, raw / f"{table}.csv", refresh)
    data = ine.read_table(path)
    is_country = data["Municipios"] == "Total Nacional"
    codes = ine.codes(data["Municipios"])
    frame = pd.DataFrame(
        {
            "level": "municipality",
            "code": codes,
            "period": parse_quarter(data["Periodo"]),
            "business_collective": collective,
            "codem_rate": codelists.mapped(data["Indicadores"], CODEM_RATE, "codem_rate"),
            "value": ine.values(data["Total"]),
        }
    )
    frame.loc[is_country, "level"] = "country"
    frame.loc[is_country, "code"] = "es"
    if not frame.loc[frame["level"] == "municipality", "code"].str.fullmatch(r"\d{5}").all():
        raise ValueError(f"Table {table}: municipal codes that aren't five digits")
    unexpected = (~data["Total"].isin(MISSING)) & frame["value"].isna()
    if unexpected.any():
        raise ValueError(f"Table {table}: unexpected non-numeric cells: {data.loc[unexpected, 'Total'].unique()[:10]}")
    if frame.loc[frame["level"] == "country", "value"].isna().any():
        raise ValueError(f"Table {table}: missing Spain values")
    return frame[frame["value"].notna()].reset_index(drop=True)


def check_net_growth(frame: pd.DataFrame, level: str) -> dict:
    """Verify net_growth_rate ≈ birth_rate - death_rate (allowing rounding tolerance 0.02 pp)."""
    wide = frame.pivot_table(index=["code", "period", "business_collective"], columns="codem_rate", values="value")
    diff = (wide["net_growth_rate"] - (wide["birth_rate"] - wide["death_rate"])).dropna().abs()
    result = {
        "level": level,
        "check": "net_growth_approx_birth_minus_death",
        "compared": int(len(diff)),
        "mismatches": int((diff > 0.02 + 1e-9).sum()),
        "max_difference": round(float(diff.max()), 6) if len(diff) else 0.0,
    }
    log.info("Check net growth of %s: %s", level, result)
    return result


def run(refresh: bool) -> None:
    raw = raw_dir(PIPELINE, date.today().isoformat())
    parts = [read_one(raw, collective, table, refresh) for collective, table in TABLES.items()]
    cells = pd.concat(parts, ignore_index=True)

    frames = {}
    checks = []
    for level in ("municipality", "country"):
        sub = cells[cells["level"] == level].drop(columns="level").reset_index(drop=True)
        checks.append(check_net_growth(sub, level))
        out = sub[["code", "period", "business_collective", "codem_rate", "value"]].copy()
        out.insert(0, "entity_id", entity_ids(out["code"], level))
        out["origin"] = "published"
        frames[level] = out.sort_values(
            ["entity_id", "period", "business_collective", "codem_rate"], ignore_index=True
        )

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)
    metadata = {
        "dataset": DATASET,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {"tables": list(TABLES.values()), "url": ine.CSV_URL},
        "raw": {
            collective: {"path": str(raw / f"{table}.csv"), "sha256": sha256(raw / f"{table}.csv")}
            for collective, table in TABLES.items()
        },
        "periods": sorted(int(p) for p in cells["period"].unique()),
        "rows_by_level": rows,
        "checks": checks,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Quarterly business demography rates (CODEM, experimental) by municipality and Spain.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
