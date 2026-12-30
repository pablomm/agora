"""
Urban Indicators (INE, Indicadores Urbanos / Urban Audit, 2026 edition, op. 10) for Spanish
municipalities over 20,000 inhabitants (up to 434 cities) and Spain as a whole.

Selects high-value urban indicators not otherwise available in Agora from four thematic tables
(paired with their national summary tables for verification):

- 69329 (check 69308): life expectancy at birth by sex (`life_expectancy`) and total fertility rate
  (`fertility_rate`), ~106–126 cities + Spain, 2012–2024.
- 69330 (check 69309): average housing prices per m² (all, flats, houses, 433 cities, 2010–2025),
  monthly housing rent statistics (median, mean, Q1, Q3, 409 cities, 2011–2024), and urban crime
  rates per 1,000 residents (total, theft/robbery, sexual offences, 424 cities, 2016–2024).
- 69333 (check 69312): urban land-use shares (%) across eight mutually exclusive categories
  (126 cities + Spain, 2014).
- 69334 (check 69313): work commute mode share (car, public transport, walking, %) and mean
  commute duration (minutes), by sex in 2021 and total in 2011 (109–126 cities + Spain).

Because INE's Urban Audit tables identify municipalities by name rather than INE code, every name
is normalised (including inverted-article forms like "Coruña, A") against Agora's municipality
gazetteer, homonyms ("Arroyomolinos", "Cieza", "Mieres", "Torrent") are disambiguated using
Urban Audit's own resident population against `population_official`, and every match is verified
to stay within 5% of official 2024 population.

    python pipelines/urban_indicators/urban_audit.py [--refresh]
"""

import argparse
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timezone

import pandas as pd

from common import codelists, ine
from common.download import sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import entity_ids, write_levels

log = logging.getLogger(__name__)

PIPELINE = "urban_indicators"

#: Split output by indicator group so each dataset's latest period matches its own data coverage.
DATASET_GROUPS = {
    "urban_life_expectancy": ["life_expectancy"],
    "urban_fertility": ["fertility_rate"],
    "urban_land_use": [
        "land_use_residential_continuous",
        "land_use_residential_discontinuous",
        "land_use_industrial_commercial",
        "land_use_transport",
        "land_use_other_artificial",
        "land_use_green_urban",
        "land_use_agricultural",
        "land_use_natural",
    ],
    "urban_commute": ["commute_car", "commute_public_transport", "commute_walk", "commute_duration"],
    "urban_housing_price": ["housing_price_m2", "housing_price_flat_m2", "housing_price_house_m2"],
    "urban_rent": ["rent_monthly_median", "rent_monthly_mean", "rent_monthly_q1", "rent_monthly_q3"],
    "urban_crime": ["crime_total", "crime_theft_robbery", "crime_sexual"],
}

#: (municipal table, national verification table, indicator label -> code)
TABLES = [
    (
        69329,
        69308,
        {
            "Esperanza de vida al nacer (Años)": "life_expectancy",
            "Número medio de hijos por mujer (Número)": "fertility_rate",
        },
    ),
    (
        69330,
        69309,
        {
            "Precio medio por metro cuadrado de la vivienda (Euros/m2)": "housing_price_m2",
            "Precio medio por metro cuadrado de la vivienda tipo piso (Euros/m2)": "housing_price_flat_m2",
            "Precio medio por metro cuadrado de la vivienda tipo unifamiliar (Euros/m2)": "housing_price_house_m2",
            "Mediana del alquiler mensual (Euros)": "rent_monthly_median",
            "Alquiler mensual medio (Euros)": "rent_monthly_mean",
            "Primer cuartil del alquiler mensual (Euros)": "rent_monthly_q1",
            "Tercer cuartil del alquiler mensual (Euros)": "rent_monthly_q3",
            "Total infracciones penales (Tasa por mil habitantes)": "crime_total",
            "Robos y hurtos (Tasa por mil habitantes)": "crime_theft_robbery",
            "Delitos contra la libertad sexual (Tasa por mil habitantes)": "crime_sexual",
        },
    ),
    (
        69333,
        69312,
        {
            "Uso del suelo (%): Tejido urbano residencial continuo": "land_use_residential_continuous",
            "Uso del suelo (%): Tejido urbano residencial discontinuo": "land_use_residential_discontinuous",
            "Uso del suelo (%): Unidades industriales, comerciales, públicas, militares y priva": "land_use_industrial_commercial",
            "Uso del suelo (%): Infraestructuras de transporte": "land_use_transport",
            "Uso del suelo (%): Otras zonas artificiales": "land_use_other_artificial",
            "Uso del suelo (%): Zonas verdes urbanas, instalaciones deportivas y de ocio": "land_use_green_urban",
            "Uso del suelo (%): Zonas agrícolas": "land_use_agricultural",
            "Uso del suelo (%): Zonas naturales": "land_use_natural",
        },
    ),
    (
        69334,
        69313,
        {
            "Porcentaje de desplazamientos al trabajo en coche (Porcentaje)": "commute_car",
            "Porcentaje de desplazamientos al trabajo en transporte público (Porcentaje)": "commute_public_transport",
            "Porcentaje de desplazamientos al trabajo a pie (Porcentaje)": "commute_walk",
            "Duración media del desplazamiento al trabajo (Minutos)": "commute_duration",
        },
    ),
]

#: Urban Audit names whose official gazetteer spelling differs beyond article inversion.
NAME_OVERRIDES = {
    "Cangas": "36008",           # Cangas de Morrazo (Pontevedra)
    "Palma de Mallorca": "07040",  # Palma (Illes Balears)
}

MISSING = {"", "..", "."}


def _norm(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", ascii_name.lower().strip())


def _flip_article(name: str) -> str:
    """Convert INE inverted-article names ('Coruña, A', 'Hospitalet..., L\\'') to natural order."""
    if ", " not in name:
        return name
    base, article = name.rsplit(", ", 1)
    return f"{article}{base}" if article.endswith("'") else f"{article} {base}"


def resolve_municipalities(demography_raw: pd.DataFrame) -> tuple[dict[str, str], dict]:
    """Map every Urban Audit municipality name to its 5-digit INE code and verify against official 2024 population."""
    muns = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet")
    pop = pd.read_parquet(DATA_DIR / "processed/population/population_official/municipality.parquet")
    pop_2024 = pop[(pop["period"] == 2024) & (pop["sex"] == "total")].set_index("code")["value"].to_dict()

    ua_pop = demography_raw[
        (demography_raw["Indicadores"] == "Población residente (Personas)")
        & (demography_raw["Sexo"] == "Total")
        & (demography_raw["Periodo"] == "2024")
        & (demography_raw["Municipios"] != "")
    ]
    ua_pop_2024 = pd.Series(ine.values(ua_pop["Total"]).to_numpy(), index=ua_pop["Municipios"]).to_dict()

    by_norm: dict[str, list[str]] = {}
    for code, name in zip(muns["ine_code"], muns["name"]):
        by_norm.setdefault(_norm(name), []).append(code)
        if "/" in name:
            for part in name.split("/"):
                by_norm.setdefault(_norm(part), []).append(code)

    names = sorted(m for m in demography_raw["Municipios"].unique() if m != "")
    mapping: dict[str, str] = {}
    disambiguated = {}
    for name in names:
        if name in NAME_OVERRIDES:
            mapping[name] = NAME_OVERRIDES[name]
            continue
        candidates = by_norm.get(_norm(name)) or by_norm.get(_norm(_flip_article(name)))
        if not candidates and "/" in name:
            for part in name.split("/"):
                candidates = by_norm.get(_norm(part)) or by_norm.get(_norm(_flip_article(part)))
                if candidates:
                    break
        if not candidates:
            raise ValueError(f"Could not match Urban Audit municipality name: {name!r}")
        unique_candidates = sorted(set(candidates))
        if len(unique_candidates) == 1:
            mapping[name] = unique_candidates[0]
        else:
            target_pop = ua_pop_2024.get(name)
            if pd.isna(target_pop):
                raise ValueError(f"Ambiguous municipality without 2024 population to disambiguate: {name!r} -> {unique_candidates}")
            best = min(unique_candidates, key=lambda c: abs((pop_2024.get(c, 0.0) or 0.0) - float(target_pop)))
            mapping[name] = best
            disambiguated[name] = {"chosen": best, "candidates": unique_candidates}

    if len(set(mapping.values())) != len(mapping):
        raise ValueError("Duplicate INE codes produced when mapping Urban Audit municipality names")

    max_rel_diff = 0.0
    checked = 0
    for name, code in mapping.items():
        p_ua, p_ref = ua_pop_2024.get(name), pop_2024.get(code)
        if pd.notna(p_ua) and pd.notna(p_ref) and p_ref > 0:
            rel = abs(float(p_ua) - float(p_ref)) / float(p_ref)
            max_rel_diff = max(max_rel_diff, rel)
            checked += 1
            if rel > 0.05:
                raise ValueError(f"Population mismatch for {name!r} -> {code}: Urban Audit {p_ua} vs official {p_ref}")

    summary = {
        "check": "municipality_name_resolution",
        "municipalities": len(mapping),
        "compared": checked,
        "mismatches": 0,
        "max_relative_pop_diff_2024": round(max_rel_diff, 5),
        "disambiguated": disambiguated,
    }
    log.info("Resolved Urban Audit municipalities: %s", summary)
    return mapping, summary


def verify_national(mun_raw: pd.DataFrame, nat_raw: pd.DataFrame, indicators: dict[str, str], table: int, nat_table: int) -> dict:
    """Confirm Total Nacional rows in the municipal table match the dedicated national summary table."""
    m_es = mun_raw[(mun_raw["Municipios"] == "") & mun_raw["Indicadores"].isin(indicators)].copy()
    n_es = nat_raw[nat_raw["Indicadores"].isin(indicators)].copy()
    m_es["val_m"] = ine.values(m_es["Total"])
    n_es["val_n"] = ine.values(n_es["Total"])
    keys = ["Indicadores", "Periodo"] + (["Sexo"] if "Sexo" in n_es.columns else [])
    merged = m_es[[*keys, "val_m"]].merge(n_es[[*keys, "val_n"]], on=keys, how="outer")
    nonnull = merged[merged["val_m"].notna() | merged["val_n"].notna()]
    diff = (nonnull["val_m"] - nonnull["val_n"]).abs()
    mismatches = int(((nonnull["val_m"].isna() != nonnull["val_n"].isna()) | (diff > 0)).sum())
    result = {
        "level": "country",
        "check": f"table_{table}_vs_{nat_table}",
        "compared": int(len(nonnull)),
        "mismatches": mismatches,
        "max_difference": float(diff.max()) if diff.notna().any() else 0.0,
    }
    log.info("Check national agreement %d vs %d: %s", table, nat_table, result)
    return result


def extract_table(raw_df: pd.DataFrame, indicators: dict[str, str], name_to_code: dict[str, str], table: int) -> pd.DataFrame:
    sub = raw_df[raw_df["Indicadores"].isin(indicators)].copy()
    value = ine.values(sub["Total"])
    unexpected = (~sub["Total"].isin(MISSING)) & value.isna()
    if unexpected.any():
        raise ValueError(f"Table {table}: unexpected non-numeric values: {sub.loc[unexpected, 'Total'].unique()[:10]}")

    is_country = sub["Municipios"] == ""
    unknown_names = set(sub.loc[~is_country, "Municipios"]) - set(name_to_code)
    if unknown_names:
        raise ValueError(f"Table {table}: unmapped municipality names: {sorted(unknown_names)}")

    sex = codelists.mapped(sub["Sexo"], codelists.SEX, "sex") if "Sexo" in sub.columns else pd.Series("total", index=sub.index)
    frame = pd.DataFrame(
        {
            "level": is_country.map({True: "country", False: "municipality"}),
            "code": sub["Municipios"].map(name_to_code).fillna("es"),
            "period": sub["Periodo"].astype(int),
            "urban_indicator": sub["Indicadores"].map(indicators),
            "sex": sex,
            "value": value,
        }
    )
    return frame[frame["value"].notna()].reset_index(drop=True)


def run(refresh: bool) -> None:
    raw = raw_dir(PIPELINE, date.today().isoformat())
    raw_files = {}
    mun_tables = {}
    nat_tables = {}
    for mun_t, nat_t, _ in TABLES:
        mun_path = ine.fetch_table(mun_t, raw / f"{mun_t}.csv", refresh)
        nat_path = ine.fetch_table(nat_t, raw / f"{nat_t}.csv", refresh)
        raw_files[str(mun_t)] = {"path": str(mun_path), "sha256": sha256(mun_path)}
        raw_files[str(nat_t)] = {"path": str(nat_path), "sha256": sha256(nat_path)}
        mun_tables[mun_t] = ine.read_table(mun_path)
        nat_tables[nat_t] = ine.read_table(nat_path)

    name_to_code, name_check = resolve_municipalities(mun_tables[69329])

    parts = []
    checks = [name_check]
    for mun_t, nat_t, indicators in TABLES:
        checks.append(verify_national(mun_tables[mun_t], nat_tables[nat_t], indicators, mun_t, nat_t))
        parts.append(extract_table(mun_tables[mun_t], indicators, name_to_code, mun_t))

    if any(c["mismatches"] for c in checks):
        raise ValueError(f"Urban Audit verification failed: {checks}")

    cells = pd.concat(parts, ignore_index=True)
    if cells.duplicated(subset=["level", "code", "period", "urban_indicator", "sex"]).any():
        raise ValueError("Duplicate cells found in Urban Audit output")

    base_out = output_dir(PIPELINE)
    for dataset_id, indicators in DATASET_GROUPS.items():
        subset = cells[cells["urban_indicator"].isin(indicators)].copy()
        frames = {}
        for level in ("municipality", "country"):
            sub = subset[subset["level"] == level].drop(columns="level").reset_index(drop=True)
            out = sub[["code", "period", "urban_indicator", "sex", "value"]].copy()
            out.insert(0, "entity_id", entity_ids(out["code"], level))
            out["origin"] = "published"
            frames[level] = out.sort_values(
                ["entity_id", "period", "urban_indicator", "sex"], ignore_index=True
            )

        out_dir = base_out / dataset_id
        rows = write_levels(frames, out_dir)
        metadata = {
            "dataset": dataset_id,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": {"tables": [mun_t for mun_t, _, _ in TABLES], "verification_tables": [nat_t for _, nat_t, _ in TABLES], "url": ine.CSV_URL},
            "raw": raw_files,
            "periods": [int(subset["period"].min()), int(subset["period"].max())],
            "rows_by_level": rows,
            "checks": checks,
        }
        (out_dir / "meta.json").write_text(json.dumps(metadata, indent=2) + "\n")
        log.info("Wrote %s: %s", out_dir, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="INE Urban Indicators (Urban Audit) for municipalities >20,000 inhabitants and Spain.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
