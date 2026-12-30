"""
Migration balances (INE, Estadística de Migraciones y Cambios de Residencia, EMCR) by municipality,
sex and migration scope (total, external, internal), every year since 2021, with provinces,
autonomous communities and Spain.

One table, 69767 ("Saldos migratorios por municipio, sexo y tipo de saldo"), publishes
municipalities, provinces and Spain with zero statistical-secrecy suppressions. Empty cells occur
only where a municipality did not yet exist (e.g. Usansolo before 2024).

Municipal balances are checked to sum exactly to the published provinces, provinces to Spain, and
external + internal to total at every level. Autonomous communities are summed from provinces.

    python pipelines/demography_vital/emcr.py [--refresh]
"""

import argparse
import json
import logging
from datetime import date, datetime, timezone

import pandas as pd

from common import codelists, ine
from common.download import sha256
from common.paths import output_dir, raw_dir
from common.rollup import ccaa_by_province, check_against, entity_ids, parent_codes, write_levels

log = logging.getLogger(__name__)

PIPELINE = "demography_vital"
DATASET = "migrations_emcr"
TABLE = 69767

SEX = {"Ambos sexos": "total", "Hombres": "male", "Mujeres": "female"}
MIGRATION_SCOPE = {
    "Saldo total": "total",
    "Saldo exterior": "external",
    "Saldo interior": "internal",
}


def read(raw, refresh: bool) -> pd.DataFrame:
    """Every published cell: level, code, period, sex, migration_scope, value."""
    data = ine.read_table(ine.fetch_table(TABLE, raw / f"{TABLE}.csv", refresh))
    frame = pd.DataFrame(
        {
            "level": "country",
            "code": "es",
            "period": data["Periodo"].astype(int),
            "sex": codelists.mapped(data["Sexo"], SEX, "sex"),
            "migration_scope": codelists.mapped(data["Tipo de saldo"], MIGRATION_SCOPE, "migration_scope"),
            "value": ine.values(data["Total"]),
        }
    )
    for level, column in (("province", "Provincias"), ("municipality", "Municipios")):
        codes = ine.codes(data[column])
        mask = codes != ""
        frame.loc[mask, "code"] = codes[mask]
        frame.loc[mask, "level"] = level
    if not frame.loc[frame["level"] == "municipality", "code"].str.fullmatch(r"\d{5}").all():
        raise ValueError("Municipal codes that aren't five digits")
    if not frame.loc[frame["level"] == "province", "code"].str.fullmatch(r"\d{2}").all():
        raise ValueError("Province codes that aren't two digits")
    if frame.loc[(data["Total"] != "") & frame["value"].isna()].any().any():
        raise ValueError("Non-empty cells that aren't numbers")
    if frame.loc[frame["level"] != "municipality", "value"].isna().any():
        raise ValueError("Provinces or Spain with empty cells")
    return frame[frame["value"].notna()].reset_index(drop=True)


def summed(child: pd.DataFrame, level: str, ccaa: pd.Series) -> pd.DataFrame:
    """`child` summed into `level`."""
    return (
        child.assign(code=parent_codes(child["code"], level, ccaa))
        .groupby(["code", "period", "sex", "migration_scope"], as_index=False)["value"]
        .sum()
    )


def check_scopes(frame: pd.DataFrame, level: str) -> dict:
    """Verify total == external + internal (and note Spain internal == 0)."""
    wide = frame.pivot_table(index=["code", "period", "sex"], columns="migration_scope", values="value")
    diff = (wide["total"] - (wide["external"] + wide["internal"])).abs()
    result = {
        "level": level,
        "check": "total_equals_external_plus_internal",
        "compared": int(len(wide)),
        "mismatches": int((diff > 0).sum()),
        "max_difference": float(diff.max()) if len(diff) else 0.0,
    }
    log.info("Check scopes of %s: %s", level, result)
    return result


def run(refresh: bool) -> None:
    raw = raw_dir(PIPELINE, date.today().isoformat())
    cells = read(raw, refresh)
    levels = {level: frame.drop(columns="level").reset_index(drop=True) for level, frame in cells.groupby("level")}
    municipal, provinces, country = levels["municipality"], levels["province"], levels["country"]

    ccaa = ccaa_by_province()
    communities = summed(provinces, "autonomous_community", ccaa)

    checks = [
        check_against(provinces, summed(municipal, "province", ccaa), "province", ["sex", "migration_scope"]),
        check_against(country, summed(provinces, "country", ccaa), "country", ["sex", "migration_scope"]),
        check_scopes(municipal, "municipality"),
        check_scopes(provinces, "province"),
        check_scopes(communities, "autonomous_community"),
        check_scopes(country, "country"),
    ]
    if any(check["mismatches"] for check in checks):
        raise ValueError(f"EMCR values that don't add up: {checks}")

    frames = {}
    for level, frame, origin in (
        ("municipality", municipal, "published"),
        ("province", provinces, "published"),
        ("autonomous_community", communities, "aggregated"),
        ("country", country, "published"),
    ):
        out = frame[["code", "period", "sex", "migration_scope", "value"]].copy()
        out.insert(0, "entity_id", entity_ids(out["code"], level))
        out["origin"] = origin
        frames[level] = out.sort_values(["entity_id", "period", "sex", "migration_scope"], ignore_index=True)

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)
    metadata = {
        "dataset": DATASET,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {"table": TABLE, "url": ine.CSV_URL},
        "raw": {"path": str(raw / f"{TABLE}.csv"), "sha256": sha256(raw / f"{TABLE}.csv")},
        "periods": [int(cells["period"].min()), int(cells["period"].max())],
        "rows_by_level": rows,
        "checks": checks,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migration balances by municipality, sex and scope (EMCR), with provinces, communities and Spain.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
