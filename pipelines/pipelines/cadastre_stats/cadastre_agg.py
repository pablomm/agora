"""
Aggregated municipal cadastral statistics from the Directorate General for Cadastre (Dirección
General del Catastro, Ministerio de Hacienda), 2012–2026.

Downloads the annual municipal statistics workbooks (`URBANA{YYYY}.xls`, `PARCELAS{YYYY}.xls`,
`RUSTICA{YYYY}.xls`) covering Territorio Común (~7,600 municipalities; excludes País Vasco and
Navarra, which manage their own foral cadastres). Produces four normalized statistical datasets:

- `cadastre_urban_uses`: urban properties (count) and cadastral value (€) by use (`total`,
  `residential`, `industrial`, `commercial`, `offices`, `leisure_hospitality`, `storage_parking`,
  `vacant_land`, `other`), rolled up to province, autonomous community and Spain (Territorio Común).
- `cadastre_parcels`: urban parcels (`total`, `vacant`, `built`), rolled up to province, autonomous
  community and Spain (Territorio Común).
- `cadastre_revision`: year of the latest cadastral valuation revision (`ULT_REVISION`), at
  municipality level only (non-additive; omitted by Catastro in 2013 and 2015).
- `cadastre_rural`: rural cadastral area (hectares) and rural cadastral value (€), normalized
  across historical unit changes (m² vs ha, € vs thousands of €) and rolled up to province,
  autonomous community and Spain (Territorio Común).

    python pipelines/cadastre_stats/cadastre_agg.py [--refresh]
"""

import argparse
import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import entity_ids, rollup, write_levels

log = logging.getLogger(__name__)

PIPELINE = "cadastre_stats"
SOURCE_PAGE = "https://www.catastro.hacienda.gob.es/es-ES/estadisticas_7.html"
BASE_URL = "https://www.catastro.hacienda.gob.es/documentos/estadisticas"
YEARS = list(range(2012, 2027))

#: Catastro keeps pre-merger municipality codes even after INE merged them; fold them into current INE codes.
MERGED_MUNICIPALITIES = {
    "15026": "15902",  # Cesuras -> Oza-Cesuras (merged 2013)
    "15063": "15902",  # Oza dos Ríos -> Oza-Cesuras (merged 2013)
    "36011": "36902",  # Cerdedo -> Cerdedo-Cotobade (merged 2016)
    "36012": "36902",  # Cotobade -> Cerdedo-Cotobade (merged 2016)
}

#: Explicit urban uses mapped to Catastro's (count_col, value_col) pairs.
EXPLICIT_USES: dict[str, tuple[str, str]] = {
    "residential": ("UU_RES", "V_CAT_RES"),
    "industrial": ("UU_INDUSTRIAL", "V_CAT_INDUSTRIAL"),
    "commercial": ("UU_COMERCIAL", "V_CAT_COMERCIAL"),
    "offices": ("UU_OFICINAS", "V_CAT_OFICINAS"),
    "leisure_hospitality": ("UU_HOSTELERIA", "V_CAT_HOSTELERIA"),
    "storage_parking": ("UU_ALMACEN", "V_CAT_ALMACEN"),
    "vacant_land": ("UU_SOLAR", "V_CAT_SOLAR"),
}

#: Remaining minor published uses grouped under `other`.
OTHER_VALUE_COLS = [
    "V_CAT_CULTURAL",
    "V_CAT_DEPORTIVO",
    "V_CAT_SINGULAR",
    "V_CAT_RELIGIOSO",
    "V_CAT_ESPECTACULOS",
    "V_CAT_SANIDAD",
    "V_CAT_AGRARIO",
    "V_CAT_BICES",
]


def fetch(kind: str, year: int, folder: Path, refresh: bool) -> Path:
    name = f"{kind}{year}.xls"
    target = folder / name
    if refresh or not target.exists() or target.stat().st_size == 0:
        download(f"{BASE_URL}/{name}", target)
    return target


def _code_series(df: pd.DataFrame, label: str) -> pd.Series:
    for candidate in ("COD_INE_MUNI", "C_INE", "CODINE", "COD_INE"):
        for col in df.columns:
            if col.strip().upper() == candidate:
                raw = df[col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
                return raw
    raise ValueError(f"{label}: municipality code column not found in {list(df.columns)}")


def _clean_codes(df: pd.DataFrame, label: str, current_muns: set[str]) -> pd.DataFrame:
    codes = _code_series(df, label)
    valid = codes.str.fullmatch(r"\d{4,5}")
    out = df.loc[valid].copy()
    out["code"] = codes[valid].str.zfill(5).replace(MERGED_MUNICIPALITIES)
    unknown = sorted(set(out["code"]) - current_muns)
    if unknown:
        raise ValueError(f"{label}: unknown municipality codes after merge mapping: {unknown}")
    return out


def parse_urbana(year: int, path: Path, current_muns: set[str]) -> tuple[pd.DataFrame, pd.DataFrame | None, dict]:
    df = pd.read_excel(path, sheet_name=0, engine="calamine")
    df = _clean_codes(df, f"URBANA{year}", current_muns)

    # Numeric coercion for all count and value columns.
    num_cols = ["UURBANAS", "V_CATASTRAL"]
    for uu_col, vc_col in EXPLICIT_USES.values():
        num_cols.extend([uu_col, vc_col])
    other_v_cols = [c for c in OTHER_VALUE_COLS if c in df.columns]
    num_cols.extend(other_v_cols)
    for col in num_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    # Compute `other` properties as exact residual (UURBANAS - sum of 7 explicit uses) so all uses sum to total.
    explicit_uu_cols = [uu for uu, _ in EXPLICIT_USES.values()]
    df["UU_OTHER"] = df["UURBANAS"] - df[explicit_uu_cols].fillna(0).sum(axis=1)
    if (df["UU_OTHER"] < 0).any():
        raise ValueError(f"URBANA{year}: negative residual properties for 'other'")

    # `other` value: sum of published minor uses (min_count=1 so all-suppressed stays NaN, 0 if UU_OTHER == 0).
    other_val = df[other_v_cols].sum(axis=1, min_count=1)
    other_val = other_val.where(df["UU_OTHER"] > 0, 0.0)
    df["V_CAT_OTHER"] = other_val

    # Set 0.0 value where a use has 0 properties (avoiding NaN for genuinely absent uses; keeping NaN for suppressed <3).
    for uu_col, vc_col in EXPLICIT_USES.values():
        df[vc_col] = df[vc_col].where(df[uu_col].fillna(0) > 0, 0.0)

    # Aggregate pre-merger components (15026+15063 -> 15902, 36011+36012 -> 36902).
    agg_cols = ["UURBANAS", "V_CATASTRAL", "UU_OTHER", "V_CAT_OTHER", *explicit_uu_cols, *[vc for _, vc in EXPLICIT_USES.values()]]
    grouped = df.groupby("code", as_index=False)[agg_cols].sum(min_count=1)

    records: list[pd.DataFrame] = []
    use_map = {
        "total": ("UURBANAS", "V_CATASTRAL"),
        **EXPLICIT_USES,
        "other": ("UU_OTHER", "V_CAT_OTHER"),
    }
    for use_code, (uu_col, vc_col) in use_map.items():
        records.append(
            pd.DataFrame(
                {
                    "code": grouped["code"],
                    "period": year,
                    "urban_use": use_code,
                    "cadastre_urban_metric": "properties",
                    "value": grouped[uu_col].round(0),
                }
            )
        )
        val_frame = pd.DataFrame(
            {
                "code": grouped["code"],
                "period": year,
                "urban_use": use_code,
                "cadastre_urban_metric": "cadastral_value",
                "value": grouped[vc_col].round(2),
            }
        )
        # Drop cells where Catastro suppressed value for data protection (<3 properties).
        records.append(val_frame[val_frame["value"].notna()])

    urban_df = pd.concat(records, ignore_index=True)

    # Verify exact partition of properties across uses.
    props = urban_df[urban_df["cadastre_urban_metric"] == "properties"]
    tot_props = props[props["urban_use"] == "total"].set_index("code")["value"]
    sum_uses = props[props["urban_use"] != "total"].groupby("code")["value"].sum()
    max_diff = float((tot_props - sum_uses).abs().max())
    if max_diff > 0:
        raise ValueError(f"URBANA{year}: urban uses properties do not add up to total (max diff {max_diff})")

    # Extract ULT_REVISION / REVISION when present (absent in 2013 and 2015).
    rev_col = "ULT_REVISION" if "ULT_REVISION" in df.columns else ("REVISION" if "REVISION" in df.columns else None)
    rev_df: pd.DataFrame | None = None
    dropped_rev = 0
    if rev_col is not None:
        rev_raw = pd.DataFrame({"code": df["code"], "rev": pd.to_numeric(df[rev_col], errors="coerce")})
        bad_rev = rev_raw["rev"].isna() | (rev_raw["rev"] < 1950) | (rev_raw["rev"] > year)
        dropped_rev = int(bad_rev.sum())
        rev_clean = rev_raw.loc[~bad_rev].groupby("code", as_index=False)["rev"].max()
        rev_df = pd.DataFrame(
            {
                "code": rev_clean["code"],
                "period": year,
                "cadastre_revision_metric": "last_revision_year",
                "value": rev_clean["rev"].astype(float),
            }
        )

    info = {
        "file": path.name,
        "sha256": sha256(path),
        "bytes": path.stat().st_size,
        "municipalities": int(len(grouped)),
        "total_properties": int(grouped["UURBANAS"].sum()),
        "total_cadastral_value_eur": round(float(grouped["V_CATASTRAL"].sum()), 2),
        "revision_available": rev_col is not None,
        "revision_invalid_dropped": dropped_rev,
    }
    log.info(
        "URBANA %d: %d muns, %s properties, %.3f T€ (rev: %s)",
        year,
        info["municipalities"],
        f"{info['total_properties']:,}",
        info["total_cadastral_value_eur"] / 1e12,
        rev_col or "absent",
    )
    return urban_df, rev_df, info


def parse_parcelas(year: int, path: Path, current_muns: set[str]) -> tuple[pd.DataFrame, dict]:
    df = pd.read_excel(path, sheet_name=0, engine="calamine")
    df = _clean_codes(df, f"PARCELAS{year}", current_muns)

    solar = pd.to_numeric(df["SOLAR_URB"], errors="coerce")
    # Per DetalleCampos.pdf, CONST_URB = CONST_SC + CONST_CP + CONST_OTRAS.
    # Computing from the three components works for 2013–2014 (where CONST_URB is omitted)
    # and fixes 2017–2018 where Catastro's CONST_URB column omitted CONST_OTRAS while PARCELAS_URB included it.
    built = (
        pd.to_numeric(df["CONST_SC"], errors="coerce")
        + pd.to_numeric(df["CONST_CP"], errors="coerce")
        + pd.to_numeric(df["CONST_OTRAS"], errors="coerce")
    )
    total = pd.to_numeric(df["PARCELAS_URB"], errors="coerce") if "PARCELAS_URB" in df.columns else solar + built

    if solar.isna().any() or built.isna().any() or total.isna().any():
        raise ValueError(f"PARCELAS{year}: missing parcel counts")
    if ((total - (solar + built)).abs() > 0).any():
        raise ValueError(f"PARCELAS{year}: PARCELAS_URB != SOLAR_URB + (CONST_SC + CONST_CP + CONST_OTRAS)")

    clean = pd.DataFrame({"code": df["code"], "total": total, "vacant": solar, "built": built})
    grouped = clean.groupby("code", as_index=False)[["total", "vacant", "built"]].sum()

    parts = [
        pd.DataFrame(
            {
                "code": grouped["code"],
                "period": year,
                "cadastre_parcel_type": ptype,
                "value": grouped[ptype].astype(float),
            }
        )
        for ptype in ("total", "vacant", "built")
    ]
    out = pd.concat(parts, ignore_index=True)

    info = {
        "file": path.name,
        "sha256": sha256(path),
        "bytes": path.stat().st_size,
        "municipalities": int(len(grouped)),
        "total_parcels": int(grouped["total"].sum()),
        "vacant_parcels": int(grouped["vacant"].sum()),
        "vacant_share_pct": round(float(grouped["vacant"].sum() / grouped["total"].sum() * 100), 3),
    }
    log.info("PARCELAS %d: %d muns, %s parcels (%.2f%% vacant)", year, info["municipalities"], f"{info['total_parcels']:,}", info["vacant_share_pct"])
    return out, info


def parse_rustica(year: int, path: Path, current_muns: set[str]) -> tuple[pd.DataFrame, dict]:
    df = pd.read_excel(path, sheet_name=0, engine="calamine")
    df = _clean_codes(df, f"RUSTICA{year}", current_muns)

    area_col = next(c for c in df.columns if "SUP" in c.upper())
    val_col = next(c for c in df.columns if "VAL" in c.upper())
    area_raw = pd.to_numeric(df[area_col], errors="coerce")
    val_raw = pd.to_numeric(df[val_col], errors="coerce")
    if area_raw.isna().any() or val_raw.isna().any():
        raise ValueError(f"RUSTICA{year}: missing rural area or value")

    # Unit harmonization across schema eras:
    # - 2019–2026: SUPERFICIE_HA_RUS (ha), VALOR_MILES_RUS (thousands of €)
    # - 2014: Superficie (ha), Valor (thousands of €)
    # - 2012, 2013, 2015–2018: SUPTOT/TOTSUP/SUPERFICIE (m²), VALCATTOT/TOTVALCAT/VALOR (€)
    area_in_ha = area_col.upper() == "SUPERFICIE_HA_RUS" or year == 2014
    val_in_thousands = val_col.upper() == "VALOR_MILES_RUS" or year == 2014

    area_ha = area_raw if area_in_ha else area_raw / 10_000.0
    val_eur = val_raw * 1_000.0 if val_in_thousands else val_raw

    total_ha = float(area_ha.sum())
    total_eur = float(val_eur.sum())
    if not (45_000_000 <= total_ha <= 50_000_000):
        raise ValueError(f"RUSTICA{year}: unexpected Territorio Común rural area {total_ha:,.1f} ha (col={area_col})")
    if not (30e9 <= total_eur <= 120e9):
        raise ValueError(f"RUSTICA{year}: unexpected Territorio Común rural value {total_eur:,.0f} € (col={val_col})")

    clean = pd.DataFrame({"code": df["code"], "area_ha": area_ha, "cadastral_value": val_eur})
    grouped = clean.groupby("code", as_index=False)[["area_ha", "cadastral_value"]].sum()

    out = pd.concat(
        [
            pd.DataFrame(
                {
                    "code": grouped["code"],
                    "period": year,
                    "cadastre_rural_metric": "area_ha",
                    "value": grouped["area_ha"].round(2),
                }
            ),
            pd.DataFrame(
                {
                    "code": grouped["code"],
                    "period": year,
                    "cadastre_rural_metric": "cadastral_value",
                    "value": grouped["cadastral_value"].round(2),
                }
            ),
        ],
        ignore_index=True,
    )

    info = {
        "file": path.name,
        "sha256": sha256(path),
        "bytes": path.stat().st_size,
        "municipalities": int(len(grouped)),
        "source_area_col": area_col,
        "source_area_unit": "ha" if area_in_ha else "m2",
        "source_value_col": val_col,
        "source_value_unit": "kEUR" if val_in_thousands else "EUR",
        "total_area_ha": round(total_ha, 2),
        "total_value_eur": round(total_eur, 2),
    }
    log.info("RUSTICA %d: %d muns, %.2f M ha, %.2f B€", year, info["municipalities"], total_ha / 1e6, total_eur / 1e9)
    return out, info


def _write_meta(folder: Path, dataset: str, retrieved: str, files_meta: dict, periods: list[int], rows: dict[str, int], extra: dict | None = None) -> None:
    metadata = {
        "dataset": dataset,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "url": SOURCE_PAGE,
            "publisher": "Dirección General del Catastro",
            "coverage": "Territorio Común (excludes País Vasco and Navarra)",
            "files": files_meta,
        },
        "periods": periods,
        "rows_by_level": rows,
        "merged_municipalities": MERGED_MUNICIPALITIES,
        **(extra or {}),
    }
    (folder / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw = raw_dir(PIPELINE, retrieved)
    current_muns = set(pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code"])["ine_code"])

    urban_parts: list[pd.DataFrame] = []
    rev_parts: list[pd.DataFrame] = []
    parcel_parts: list[pd.DataFrame] = []
    rural_parts: list[pd.DataFrame] = []

    urbana_meta: dict[str, dict] = {}
    parcelas_meta: dict[str, dict] = {}
    rustica_meta: dict[str, dict] = {}

    for year in YEARS:
        u_path = fetch("URBANA", year, raw, refresh)
        p_path = fetch("PARCELAS", year, raw, refresh)
        r_path = fetch("RUSTICA", year, raw, refresh)

        u_df, rev_df, u_info = parse_urbana(year, u_path, current_muns)
        p_df, p_info = parse_parcelas(year, p_path, current_muns)
        r_df, r_info = parse_rustica(year, r_path, current_muns)

        urban_parts.append(u_df)
        if rev_df is not None:
            rev_parts.append(rev_df)
        parcel_parts.append(p_df)
        rural_parts.append(r_df)

        urbana_meta[str(year)] = u_info
        parcelas_meta[str(year)] = p_info
        rustica_meta[str(year)] = r_info

    base_out = output_dir(PIPELINE)

    # 1. cadastre_urban_uses
    urban_frames = rollup(pd.concat(urban_parts, ignore_index=True), "municipality", ["urban_use", "cadastre_urban_metric"])
    urban_dir = base_out / "cadastre_urban_uses"
    urban_rows = write_levels(urban_frames, urban_dir)
    _write_meta(urban_dir, "cadastre_urban_uses", retrieved, urbana_meta, [min(YEARS), max(YEARS)], urban_rows)

    # 2. cadastre_parcels
    parcel_frames = rollup(pd.concat(parcel_parts, ignore_index=True), "municipality", ["cadastre_parcel_type"])
    parcel_dir = base_out / "cadastre_parcels"
    parcel_rows = write_levels(parcel_frames, parcel_dir)
    _write_meta(parcel_dir, "cadastre_parcels", retrieved, parcelas_meta, [min(YEARS), max(YEARS)], parcel_rows)

    # 3. cadastre_revision (municipality only, non-additive)
    rev_base = pd.concat(rev_parts, ignore_index=True)
    rev_base.insert(0, "entity_id", entity_ids(rev_base["code"], "municipality"))
    rev_base["origin"] = "published"
    rev_base = rev_base.sort_values(["entity_id", "period", "cadastre_revision_metric"], ignore_index=True)
    rev_dir = base_out / "cadastre_revision"
    rev_rows = write_levels({"municipality": rev_base}, rev_dir)
    rev_years = sorted(int(y) for y in rev_base["period"].unique())
    _write_meta(
        rev_dir,
        "cadastre_revision",
        retrieved,
        {str(y): urbana_meta[str(y)] for y in rev_years},
        rev_years,
        rev_rows,
        {"note": "ULT_REVISION was not published by Catastro in 2013 or 2015; invalid values (<1950) dropped."},
    )

    # 4. cadastre_rural
    rural_frames = rollup(pd.concat(rural_parts, ignore_index=True), "municipality", ["cadastre_rural_metric"])
    rural_dir = base_out / "cadastre_rural"
    rural_rows = write_levels(rural_frames, rural_dir)
    _write_meta(rural_dir, "cadastre_rural", retrieved, rustica_meta, [min(YEARS), max(YEARS)], rural_rows)

    log.info("Finished cadastre_stats: urban=%s parcels=%s revision=%s rural=%s", urban_rows, parcel_rows, rev_rows, rural_rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aggregated municipal cadastral statistics (2012–2026) from Dirección General del Catastro.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
