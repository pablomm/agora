"""
Reference rental prices (MIVAU, SERPAVI — Sistema Estatal de Referencia del Precio del Alquiler
de Vivienda): median, 25th and 75th percentile monthly rent (per m² and total), median/quartile
surface area, and witness counts, by housing type (collective and single-family), from census
sections to autonomous communities, yearly 2011–2024.

Built by MIVAU from AEAT and foral tax returns (Modelo 100) linked to Cadastre: common-regime
territories cover 2011–2024; Navarre joins in 2021, Gipuzkoa in 2022, and Álava, Bizkaia and
the Basque Country aggregate in 2024. Units with too few rented dwellings are hidden.
Every level is kept as published (`origin = "published"`).

    python pipelines/housing/serpavi.py [--refresh]
"""

import argparse
import json
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from python_calamine import CalamineWorkbook

from common.download import download, sha256
from common.paths import output_dir, raw_dir
from common.rollup import entity_ids, write_levels

log = logging.getLogger(__name__)

PIPELINE = "housing"
DATASET = "rent_prices_serpavi"
SOURCE_PAGE = "https://www.mivau.gob.es/vivienda/alquila-bien-es-tu-derecho/serpavi"
DATA_URL = (
    "https://cdn.mivau.gob.es/portal-web-mivau/vivienda/serpavi/"
    "2026-03_09_bd_SERPAVI_2011-2024%20-%20DEFINITIVO%20WEB_v2.xlsx"
)
RAW_FILENAME = "serpavi_2011_2024.xlsx"

#: Sheet name, Agora territorial level, code column name, and expected zero-padded digit width.
SHEETS = [
    ("Secciones censales", "census_section", "CUSEC", 10),
    ("Distritos", "census_district", "CUDIS", 7),
    ("Municipios", "municipality", "CUMUN", 5),
    ("Provincias", "province", "CPRO", 2),
    ("CCAA", "autonomous_community", "CCAA", 2),
]

#: Column prefix (before _{YY}) -> (housing_type, rent_metric).
PREFIX_MAP: dict[str, tuple[str, str]] = {
    "BI_ALVHEPCO_TVC": ("collective", "witnesses"),
    "BI_ALVHEPCO_TVU": ("single_family", "witnesses"),
    "ALQM2_LV_M_VC": ("collective", "rent_sqm_median"),
    "ALQM2_LV_25_VC": ("collective", "rent_sqm_p25"),
    "ALQM2_LV_75_VC": ("collective", "rent_sqm_p75"),
    "ALQM2_LV_M_VU": ("single_family", "rent_sqm_median"),
    "ALQM2_LV_25_VU": ("single_family", "rent_sqm_p25"),
    "ALQM2_LV_75_VU": ("single_family", "rent_sqm_p75"),
    "ALQTBID12_M_VC": ("collective", "rent_monthly_median"),
    "ALQTBID12_25_VC": ("collective", "rent_monthly_p25"),
    "ALQTBID12_75_VC": ("collective", "rent_monthly_p75"),
    "ALQTBID12_M_VU": ("single_family", "rent_monthly_median"),
    "ALQTBID12_25_VU": ("single_family", "rent_monthly_p25"),
    "ALQTBID12_75_VU": ("single_family", "rent_monthly_p75"),
    "SLVM2_M_VC": ("collective", "surface_median"),
    "SLVM2_25_VC": ("collective", "surface_p25"),
    "SLVM2_75_VC": ("collective", "surface_p75"),
    "SLVM2_M_VU": ("single_family", "surface_median"),
    "SLVM2_25_VU": ("single_family", "surface_p25"),
    "SLVM2_75_VU": ("single_family", "surface_p75"),
}

COL_PATTERN = re.compile(r"^(.+)_(\d{2})$")


def normalize_code(value: object, width: int) -> str | None:
    """Normalizes string or numeric Excel code cells to a zero-padded `width`-digit string."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and np.isnan(value):
            return None
        return str(int(round(value))).zfill(width)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(".0"):
        text = text[:-2]
    return text.zfill(width)


def parse_sheet(wb: CalamineWorkbook, sheet_name: str, level: str, code_col: str, width: int) -> pd.DataFrame:
    """Reads one SERPAVI territorial sheet into a tidy frame: entity_id, code, period, housing_type, rent_metric, value, origin."""
    rows = wb.get_sheet_by_name(sheet_name).to_python()
    header = [str(c).strip() for c in rows[0]]
    code_idx = header.index(code_col)

    metric_cols: list[tuple[int, int, str, str]] = []
    for idx, name in enumerate(header):
        match = COL_PATTERN.match(name)
        if not match:
            continue
        prefix, yy = match.group(1), match.group(2)
        if prefix not in PREFIX_MAP:
            raise ValueError(f"{sheet_name}: unknown metric column prefix {prefix!r} ({name})")
        htype, metric = PREFIX_MAP[prefix]
        metric_cols.append((idx, 2000 + int(yy), htype, metric))

    if not metric_cols:
        raise ValueError(f"{sheet_name}: no metric columns found")

    codes: list[str] = []
    valid_rows: list[list] = []
    for row in rows[1:]:
        code = normalize_code(row[code_idx], width)
        if code is None:
            continue
        if not (len(code) == width and code.isdigit()):
            raise ValueError(f"{sheet_name}: invalid {level} code {row[code_idx]!r} -> {code!r}")
        codes.append(code)
        valid_rows.append(row)

    if len(codes) != len(set(codes)):
        raise ValueError(f"{sheet_name}: duplicate {level} codes")

    # Build numeric matrix for all metric columns at once (fast, minimal overhead).
    n_rows = len(valid_rows)
    codes_arr = np.array(codes, dtype=object)
    chunks: list[pd.DataFrame] = []
    for col_idx, year, htype, metric in metric_cols:
        vals = np.fromiter(
            (
                float(r[col_idx])
                if isinstance(r[col_idx], (int, float)) and not (isinstance(r[col_idx], float) and np.isnan(r[col_idx]))
                else np.nan
                for r in valid_rows
            ),
            dtype=np.float64,
            count=n_rows,
        )
        mask = ~np.isnan(vals)
        if not mask.any():
            continue
        chunks.append(
            pd.DataFrame(
                {
                    "code": codes_arr[mask],
                    "period": np.int32(year),
                    "housing_type": htype,
                    "rent_metric": metric,
                    "value": vals[mask],
                }
            )
        )

    frame = pd.concat(chunks, ignore_index=True)
    frame.insert(0, "entity_id", entity_ids(frame["code"], level))
    frame["origin"] = "published"
    frame = frame.sort_values(["entity_id", "period", "housing_type", "rent_metric"], ignore_index=True)
    log.info(
        "%s (%s): %d rows, %d entities, periods %d–%d",
        level,
        sheet_name,
        len(frame),
        frame["entity_id"].nunique(),
        int(frame["period"].min()),
        int(frame["period"].max()),
    )
    return frame


#: Known MIVAU source spreadsheet quirks (level, code, period, housing_type) -> explanation.
KNOWN_WITNESS_ANOMALIES: dict[tuple[str, str, int, str], str] = {
    (
        "municipality_vs_province",
        "50",
        2022,
        "collective",
    ): "MIVAU's Municipios sheet has a stray float 103.3832 in BI_ALVHEPCO_TVC_22 for 50275 Valmadrid (a ~120-inhabitant municipality with 0 collective witnesses in its census section).",
}


def witness_coverage_checks(frames: dict[str, pd.DataFrame]) -> list[dict]:
    """
    Compares summed witnesses at each lower level against province totals for matching
    (province, period, housing_type) keys, and province sums against CCAA totals for published
    CCAA-year pairs (note: Gipuzkoa is published in 2022–2023 before País Vasco joins in 2024).
    """
    from common.rollup import ccaa_by_province, parent_codes

    ccaa_map = ccaa_by_province()
    prov_w = (
        frames["province"]
        .query("rent_metric == 'witnesses'")
        .set_index(["code", "period", "housing_type"])["value"]
    )
    checks = []
    for level in ("census_section", "census_district", "municipality"):
        label = f"{level}_vs_province"
        sub = frames[level].query("rent_metric == 'witnesses'").copy()
        sub["code"] = sub["code"].str[:2]
        summed = sub.groupby(["code", "period", "housing_type"])["value"].sum()
        aligned = prov_w.to_frame("published").join(summed.to_frame("summed"), how="inner")
        diff = (aligned["summed"] - aligned["published"]).abs()
        over_mask = aligned["summed"] > aligned["published"] + 1e-6
        known_mask = pd.Series(
            [(label, code, int(period), htype) in KNOWN_WITNESS_ANOMALIES for code, period, htype in aligned.index],
            index=aligned.index,
            dtype=bool,
        )
        unexpected = over_mask & ~known_mask
        known_rows = [
            {
                "code": code,
                "period": int(period),
                "housing_type": htype,
                "published": float(row["published"]),
                "summed": float(row["summed"]),
                "why": KNOWN_WITNESS_ANOMALIES[(label, code, int(period), htype)],
            }
            for (code, period, htype), row in aligned[over_mask & known_mask].iterrows()
        ]
        checks.append(
            {
                "level": label,
                "compared": int(len(aligned)),
                "mismatches": int(unexpected.sum()),
                "max_difference": float((aligned.loc[~known_mask, "summed"] - aligned.loc[~known_mask, "published"]).clip(lower=0).max())
                if (~known_mask).any()
                else 0.0,
                "exact_matches": int((diff <= 1e-6).sum()),
                "known_differences": known_rows,
            }
        )

    ccaa_w = (
        frames["autonomous_community"]
        .query("rent_metric == 'witnesses'")
        .set_index(["code", "period", "housing_type"])["value"]
    )
    prov_sub = frames["province"].query("rent_metric == 'witnesses'").copy()
    prov_sub["code"] = parent_codes(prov_sub["code"], "autonomous_community", ccaa_map)
    prov_sum = prov_sub.groupby(["code", "period", "housing_type"])["value"].sum()
    aligned_ccaa = ccaa_w.to_frame("published").join(prov_sum.to_frame("summed"), how="inner")
    diff_ccaa = (aligned_ccaa["summed"] - aligned_ccaa["published"]).abs()
    checks.append(
        {
            "level": "province_vs_autonomous_community",
            "compared": int(len(aligned_ccaa)),
            "mismatches": int((diff_ccaa > 1e-6).sum()),
            "max_difference": float(diff_ccaa.max()) if len(aligned_ccaa) else 0.0,
        }
    )
    return checks


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw = raw_dir(PIPELINE, retrieved)
    xlsx_path: Path = raw / RAW_FILENAME
    if refresh or not xlsx_path.exists():
        download(DATA_URL, xlsx_path)
    else:
        log.info("Using today's download %s", xlsx_path)

    log.info("Opening %s", xlsx_path)
    wb = CalamineWorkbook.from_path(str(xlsx_path))
    frames = {
        level: parse_sheet(wb, sheet_name, level, code_col, width)
        for sheet_name, level, code_col, width in SHEETS
    }

    periods = sorted({int(p) for f in frames.values() for p in f["period"].unique()})
    checks = witness_coverage_checks(frames)
    if any(c["mismatches"] for c in checks):
        raise ValueError(f"Lower-level witness counts exceed CCAA totals: {checks}")

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)
    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "page": SOURCE_PAGE,
            "url": DATA_URL,
            "sheets": [s[0] for s in SHEETS],
            "note": (
                "AEAT and foral Modelo 100 + Catastro. Common-regime territories cover 2011–2024; "
                "Navarre joins in 2021, Gipuzkoa in 2022, and Álava, Bizkaia and Basque Country CCAA in 2024. "
                "Units with few witnesses are suppressed."
            ),
        },
        "raw": {xlsx_path.name: sha256(xlsx_path)},
        "periods": periods,
        "rows_by_level": rows,
        "entities_by_level": {level: int(f["entity_id"].nunique()) for level, f in frames.items()},
        "checks": checks,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SERPAVI rental prices (MIVAU), census sections to autonomous communities.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
