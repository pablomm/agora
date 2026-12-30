"""
Vital events (INE, Movimiento Natural de la Población, MNP — Resumen municipal desde 1996) by
municipality, every year since 1996, aggregated to provinces, autonomous communities and Spain.

Table 82140 publishes live births (by mother's residence), deaths (by residence), natural population
change (crecimiento vegetativo), marriages (by residence), and late fetal deaths for every
municipality since 1996, with zero statistical-secrecy suppressions. Empty cells occur only in
years when a municipality did not yet exist or had already merged; historical merged municipalities
(such as Cesuras, Oza dos Ríos, Cerdedo, Cotobade, Darrícal and Pedrosa del Rey) are retained in
their active years so provincial, regional and national sums match the historical reality exactly.

    python pipelines/demography_vital/mnp.py [--refresh]
"""

import argparse
import json
import logging
from datetime import date, datetime, timezone

import pandas as pd

from common import codelists, ine
from common.download import sha256
from common.paths import output_dir, raw_dir
from common.rollup import rollup, write_levels

log = logging.getLogger(__name__)

PIPELINE = "demography_vital"
DATASET = "vital_events_mnp"
TABLE = 82140

VITAL_EVENT = {
    "Nacidos vivos por residencia materna": "births",
    "Fallecidos por el lugar de residencia": "deaths",
    "Crecimiento vegetativo": "natural_balance",
    "Matrimonios por el lugar en que han fijado residencia": "marriages",
    "Muertes fetales tardías por residencia materna": "late_fetal_deaths",
}


def read(raw, refresh: bool) -> pd.DataFrame:
    """Every published municipal cell: code, period, vital_event, value."""
    data = ine.read_table(ine.fetch_table(TABLE, raw / f"{TABLE}.csv", refresh))
    frame = pd.DataFrame(
        {
            "code": ine.codes(data["Municipios"]),
            "period": data["Periodo"].astype(int),
            "vital_event": codelists.mapped(data["Conceptos demógraficos"], VITAL_EVENT, "vital_event"),
            "value": ine.values(data["Total"]),
        }
    )
    if not frame["code"].str.fullmatch(r"\d{5}").all():
        raise ValueError("Municipal codes that aren't five digits")
    if frame.loc[(data["Total"] != "") & frame["value"].isna()].any().any():
        raise ValueError("Non-empty cells that aren't numbers")
    return frame[frame["value"].notna()].reset_index(drop=True)


def check_natural_balance(frame: pd.DataFrame, level: str) -> dict:
    """Verify natural_balance == births - deaths everywhere both are published."""
    wide = frame.pivot_table(index=["code", "period"], columns="vital_event", values="value")
    diff = (wide["natural_balance"] - (wide["births"] - wide["deaths"])).dropna().abs()
    result = {
        "level": level,
        "check": "natural_balance_equals_births_minus_deaths",
        "compared": int(len(diff)),
        "mismatches": int((diff > 0).sum()),
        "max_difference": float(diff.max()) if len(diff) else 0.0,
    }
    log.info("Check natural balance of %s: %s", level, result)
    return result


def run(refresh: bool) -> None:
    raw = raw_dir(PIPELINE, date.today().isoformat())
    base = read(raw, refresh)
    levels = rollup(base, "municipality", ["vital_event"])

    checks = [check_natural_balance(frame, level) for level, frame in levels.items()]
    if any(check["mismatches"] for check in checks):
        raise ValueError(f"MNP natural balance mismatches: {checks}")

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(levels, out)
    metadata = {
        "dataset": DATASET,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {"table": TABLE, "url": ine.CSV_URL},
        "raw": {"path": str(raw / f"{TABLE}.csv"), "sha256": sha256(raw / f"{TABLE}.csv")},
        "periods": [int(base["period"].min()), int(base["period"].max())],
        "rows_by_level": rows,
        "checks": checks,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Vital events (MNP) by municipality since 1996, aggregated up.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
