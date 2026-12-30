"""
Social Security affiliates (TGSS — Afiliados a la Seguridad Social por municipio y régimen, último
día de mes), monthly from January 2024 onwards, at municipality, province, autonomous community
and country level.

Each monthly Excel workbook published by TGSS contains:
- every municipality (5-digit INE code) with counts by regime (`general`, `agriculture`, `domestic`,
  `sea`, `self_employed`, `coal`) and `total`;
- `NO DISTRIBUIDOS (*)` per province (including non-professional caregivers not assigned to a
  municipality);
- exact `PROVINCIAL` totals per province (all 52 provinces, including `NO DISTRIBUIDOS`);
- exact `NACIONAL` totals.

Statistical secrecy handling (zero fabrication):
- Individual regime cells masked as `<5` at municipal level are left out (never imputed or guessed).
- Where a municipality has one or more `<5` regime cells, TGSS publishes `TOTAL` as a lower bound
  `>=N` (equal to the sum of known regimes plus 1 per `<5` cell). Exact totals are stored with
  `origin = "published"`, and `>=N` published lower bounds are stored as `N` with
  `origin = "lower_bound"` so mid-sized and large cities (e.g. Terrassa, Getafe, Alcalá de Henares,
  which have `<5` affiliates in the sea regime) remain available without guessing hidden counts.
- At provincial level, published `PROVINCIAL` rows are used directly (`origin = "published"`). When
  a single province in a month has a `<5` regime cell (e.g. Ceuta in agriculture), the exact value
  is uniquely determined by `NACIONAL - sum(other 51 provinces)` (`origin = "derived"`).
- Autonomous communities are summed from the 52 provinces (`origin = "aggregated"`), and Spain is
  kept as published (`NACIONAL`, `origin = "published"`), checked against the sum of provinces.

    python pipelines/social_security/affiliates.py [--refresh]
"""

import argparse
import json
import logging
import re
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd
import requests

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import COUNTRY_ID, ccaa_by_province, entity_ids, write_levels

log = logging.getLogger(__name__)

PIPELINE = "social_security"
DATASET = "ss_affiliates"
PORTAL_URL = (
    "https://www.seg-social.es/wps/portal/wss/internet/"
    "EstadisticasPresupuestosEstudios/Estadisticas/EST8/EST10/EST305/"
    "c43ad8ea-fe79-4329-ac8e-e5758f3c4d7a/6609c55f-65e4-4e64-b1ab-8917fce27a84"
)
BASE_URL = "https://www.seg-social.es"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AgoraPipelines/1.0)"}

#: Column index -> ss_regime code in TGSS monthly Excel sheets (0-based).
REGIME_COLUMNS: list[tuple[int, str]] = [
    (3, "general"),
    (4, "agriculture"),
    (5, "domestic"),
    (6, "sea"),
    (7, "self_employed"),
    (8, "coal"),
    (9, "total"),
]
COMPONENT_REGIMES = ["general", "agriculture", "domestic", "sea", "self_employed", "coal"]

SPANISH_MONTHS = {
    "ENERO": 1,
    "FEBRERO": 2,
    "MARZO": 3,
    "ABRIL": 4,
    "MAYO": 5,
    "JUNIO": 6,
    "JULIO": 7,
    "AGOSTO": 8,
    "SEPTIEMBRE": 9,
    "SETIEMBRE": 9,
    "OCTUBRE": 10,
    "NOVIEMBRE": 11,
    "DICIEMBRE": 12,
}


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


def discover_files() -> list[tuple[int, str]]:
    """Scrapes the TGSS portal page and returns sorted (YYYYMM, absolute_url) pairs."""
    response = requests.get(PORTAL_URL, headers=HEADERS, timeout=30)
    response.raise_for_status()
    parser = _LinkParser()
    parser.feed(response.text)

    found: dict[int, str] = {}
    for href in parser.links:
        if "/descarga/" not in href:
            continue
        # Handles Muni112026, Muni0226R, Muni1026, etc.
        match = re.search(r"/Muni(\d{2})(\d{2,4})([A-Za-z]?)(?:$|\?)", href)
        if not match:
            continue
        month = int(match.group(1))
        year_raw = match.group(2)
        year = int(year_raw) if len(year_raw) == 4 else 2000 + int(year_raw)
        if not (1 <= month <= 12 and 2020 <= year <= 2035):
            continue
        period = year * 100 + month
        url = urljoin(BASE_URL, href)
        # Prefer revised file (suffix like 'R') if both appear for the same period.
        if period not in found or match.group(3):
            found[period] = url

    result = sorted(found.items())
    if not result:
        raise RuntimeError(f"No TGSS affiliate Excel links discovered at {PORTAL_URL}")
    log.info("Discovered %d monthly TGSS files (%d–%d)", len(result), result[0][0], result[-1][0])
    return result


def fetch_files(files: list[tuple[int, str]], folder: Path, refresh: bool) -> list[tuple[int, str, Path]]:
    downloaded = []
    for period, url in files:
        target = folder / f"Muni{period}.xlsx"
        if refresh or not target.exists():
            download(url, target)
        else:
            log.info("Using cached %s", target.name)
        downloaded.append((period, url, target))
    return downloaded


def _parse_cell(raw_val) -> tuple[float | None, str]:
    """
    Returns (numeric_value, kind) where kind is:
    - "exact": exact numeric count
    - "lower_bound": TGSS `>=N` lower bound on TOTAL
    - "lt5": TGSS `<5` masked cell (value is None)
    - "empty": blank or unparseable (value is None)
    """
    if pd.isna(raw_val):
        return None, "empty"
    if isinstance(raw_val, (int, float)):
        return float(raw_val), "exact"
    text = str(raw_val).strip()
    if not text:
        return None, "empty"
    if text == "<5":
        return None, "lt5"
    if text.startswith(">="):
        cleaned = text[2:].strip().replace(".", "").replace(",", ".")
        val = pd.to_numeric(cleaned, errors="coerce")
        if pd.notna(val):
            return float(val), "lower_bound"
        return None, "empty"
    cleaned = text.replace(".", "").replace(",", ".")
    val = pd.to_numeric(cleaned, errors="coerce")
    if pd.notna(val):
        return float(val), "exact"
    return None, "empty"


def _verify_sheet_period(df: pd.DataFrame, expected_period: int, path: Path) -> None:
    """Checks row 0 'FECHA DE DATOS: MES DE AÑO' against the expected YYYYMM period."""
    first = str(df.iloc[0, 0]) if len(df) else ""
    match = re.search(r"([A-ZÁÉÍÓÚÑ]+)\s+DE\s+(\d{4})", first.upper())
    if match:
        month = SPANISH_MONTHS.get(match.group(1))
        year = int(match.group(2))
        if month is not None and year * 100 + month != expected_period:
            raise ValueError(f"{path.name}: sheet says {year * 100 + month}, expected {expected_period} ({first!r})")


def _verify_header(df: pd.DataFrame, path: Path) -> None:
    """Confirms the expected TGSS column order."""
    headers = [str(df.iloc[1, idx]).strip().lower() for idx, _ in REGIME_COLUMNS]
    expected_tokens = ["general", "agrario", "hogar", "mar", "autónomo", "carbón", "total"]
    for got, token in zip(headers, expected_tokens):
        if token not in got and token.replace("ó", "o") not in got.replace("ó", "o"):
            raise ValueError(f"{path.name}: unexpected header {headers!r}")


def parse_month(period: int, path: Path) -> tuple[list[dict], list[dict], list[dict], dict]:
    """
    Parses one monthly TGSS workbook into municipality, province, and country record lists
    plus per-month censoring statistics.
    """
    df = pd.read_excel(path, engine="calamine", header=None)
    _verify_sheet_period(df, period, path)
    _verify_header(df, path)

    mun_records: list[dict] = []
    prov_raw: dict[tuple[str, str], tuple[float | None, str]] = {}
    nac_raw: dict[str, float] = {}

    lt5_counts = {regime: 0 for regime in COMPONENT_REGIMES}
    mun_total_exact = 0
    mun_total_lower_bound = 0

    col0 = df[0].fillna("").astype(str).str.strip()
    col1 = df[1].fillna("").astype(str).str.strip()

    for idx in range(2, len(df)):
        c0 = col0.iat[idx]
        c1 = col1.iat[idx]
        if not c0 and not c1:
            continue

        # National total row
        if c0.upper() == "NACIONAL":
            for col_idx, regime in REGIME_COLUMNS:
                val, kind = _parse_cell(df.iat[idx, col_idx])
                if kind == "exact" and val is not None:
                    nac_raw[regime] = val
            continue

        # Provincial total row
        if c1.upper() == "PROVINCIAL":
            pmatch = re.match(r"^(\d{2})\b", c0)
            if not pmatch:
                continue
            prov_code = pmatch.group(1)
            for col_idx, regime in REGIME_COLUMNS:
                prov_raw[(prov_code, regime)] = _parse_cell(df.iat[idx, col_idx])
            continue

        # Municipality row (5-digit INE code at start of col 1)
        mmatch = re.match(r"^(\d{5})\s", c1)
        if not mmatch:
            continue
        mun_code = mmatch.group(1)
        for col_idx, regime in REGIME_COLUMNS:
            val, kind = _parse_cell(df.iat[idx, col_idx])
            if regime == "total":
                if kind == "exact" and val is not None:
                    mun_records.append({"code": mun_code, "period": period, "ss_regime": "total", "value": val, "origin": "published"})
                    mun_total_exact += 1
                elif kind == "lower_bound" and val is not None:
                    mun_records.append({"code": mun_code, "period": period, "ss_regime": "total", "value": val, "origin": "lower_bound"})
                    mun_total_lower_bound += 1
            else:
                if kind == "exact" and val is not None:
                    mun_records.append({"code": mun_code, "period": period, "ss_regime": regime, "value": val, "origin": "published"})
                elif kind == "lt5":
                    lt5_counts[regime] += 1

    # Resolve provinces: use published values; if exactly one province is masked (<5 or >=N) for a
    # regime, derive its exact value from NACIONAL - sum(other 51 provinces) without guesswork.
    prov_codes = sorted({code for code, _ in prov_raw})
    if len(prov_codes) != 52:
        raise ValueError(f"{path.name}: expected 52 provinces, found {len(prov_codes)}")

    prov_records: list[dict] = []
    prov_derived = 0
    for regime in [*COMPONENT_REGIMES, "total"]:
        masked_provs = [p for p in prov_codes if prov_raw[(p, regime)][1] != "exact"]
        for p in prov_codes:
            val, kind = prov_raw[(p, regime)]
            if kind == "exact" and val is not None:
                prov_records.append({"code": p, "period": period, "ss_regime": regime, "value": val, "origin": "published"})
            elif len(masked_provs) == 1 and regime in nac_raw:
                known_sum = sum(prov_raw[(op, regime)][0] for op in prov_codes if op != p)
                derived = round(nac_raw[regime] - known_sum)
                # Sanity check: for <5 regime cells, derived must be in [1, 4]; for >=N total, derived >= N.
                if (kind == "lt5" and 1 <= derived <= 4) or (kind == "lower_bound" and val is not None and derived >= val):
                    prov_records.append({"code": p, "period": period, "ss_regime": regime, "value": float(derived), "origin": "derived"})
                    prov_derived += 1
                elif kind == "lower_bound" and val is not None:
                    prov_records.append({"code": p, "period": period, "ss_regime": regime, "value": val, "origin": "lower_bound"})
            elif kind == "lower_bound" and val is not None:
                prov_records.append({"code": p, "period": period, "ss_regime": regime, "value": val, "origin": "lower_bound"})

    country_records = [
        {"code": "es", "period": period, "ss_regime": regime, "value": val, "origin": "published"}
        for regime, val in nac_raw.items()
    ]

    stats = {
        "period": period,
        "mun_total_exact": mun_total_exact,
        "mun_total_lower_bound": mun_total_lower_bound,
        "mun_lt5_by_regime": lt5_counts,
        "prov_derived_from_national": prov_derived,
    }
    return mun_records, prov_records, country_records, stats


def build_levels(
    mun_df: pd.DataFrame,
    prov_df: pd.DataFrame,
    country_df: pd.DataFrame,
) -> tuple[dict[str, pd.DataFrame], list[dict]]:
    """Assembles the 4 territorial Parquet frames and runs national reconciliation checks."""
    ccaa_map = ccaa_by_province()

    # Check municipality codes against Agora's current municipal cartography
    valid_muns = set(
        pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code"])["ine_code"]
    )
    unknown_muns = sorted(set(mun_df["code"].unique()) - valid_muns)
    if unknown_muns:
        log.warning("Filtering %d municipality codes absent from current cartography: %s", len(unknown_muns), unknown_muns[:10])
        mun_df = mun_df[mun_df["code"].isin(valid_muns)].copy()

    # Aggregate provinces -> autonomous communities
    ccaa_df = (
        prov_df.assign(code=prov_df["code"].map(ccaa_map))
        .groupby(["code", "period", "ss_regime"], as_index=False)["value"]
        .sum(min_count=1)
    )
    ccaa_df["origin"] = "aggregated"

    # Cross-check sum(provinces) vs published NACIONAL
    prov_sum = prov_df.groupby(["period", "ss_regime"], as_index=False)["value"].sum(min_count=1)
    merged = country_df.merge(prov_sum, on=["period", "ss_regime"], suffixes=("_published", "_aggregated"))
    diff = (merged["value_published"] - merged["value_aggregated"]).abs()
    country_check = {
        "level": "country",
        "compared": int(len(merged)),
        "mismatches": int((diff > 0.5).sum()),
        "max_difference": float(diff.max()) if len(diff) else 0.0,
    }
    log.info("Country check (sum of 52 provinces vs published NACIONAL): %s", country_check)

    frames: dict[str, pd.DataFrame] = {}
    for level, frame in [
        ("municipality", mun_df),
        ("province", prov_df),
        ("autonomous_community", ccaa_df),
        ("country", country_df),
    ]:
        out = frame[["code", "period", "ss_regime", "value", "origin"]].copy()
        out["period"] = out["period"].astype("int64")
        out["value"] = out["value"].astype("float64")
        out.insert(0, "entity_id", COUNTRY_ID if level == "country" else entity_ids(out["code"], level))
        frames[level] = out.sort_values(["entity_id", "period", "ss_regime"], ignore_index=True)
        log.info("%s: %d rows, %d entities, %d periods", level, len(out), out["entity_id"].nunique(), out["period"].nunique())

    return frames, [country_check], unknown_muns


def run(refresh: bool = False) -> None:
    version = date.today().isoformat()
    raw = raw_dir(PIPELINE, f"affiliates-{version}")
    files = discover_files()
    downloaded = fetch_files(files, raw, refresh)

    all_mun: list[dict] = []
    all_prov: list[dict] = []
    all_country: list[dict] = []
    monthly_stats: list[dict] = []

    for period, _, path in downloaded:
        m_rec, p_rec, c_rec, stats = parse_month(period, path)
        all_mun.extend(m_rec)
        all_prov.extend(p_rec)
        all_country.extend(c_rec)
        monthly_stats.append(stats)

    mun_df = pd.DataFrame(all_mun)
    prov_df = pd.DataFrame(all_prov)
    country_df = pd.DataFrame(all_country)

    frames, checks, unknown_muns = build_levels(mun_df, prov_df, country_df)
    folder = output_dir(PIPELINE) / DATASET
    counts = write_levels(frames, folder)

    periods = sorted(int(p) for p in frames["country"]["period"].unique())
    meta = {
        "dataset": DATASET,
        "retrieved_at": version,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "kind": "tgss_excel",
            "publisher": "TGSS (Seguridad Social)",
            "url": PORTAL_URL,
            "files": [{"period": period, "url": url, "file": path.name, "bytes": path.stat().st_size, "sha256": sha256(path)} for period, url, path in downloaded],
        },
        "periods": {"min": periods[0], "max": periods[-1], "count": len(periods)},
        "rows": counts,
        "entities": {level: int(frame["entity_id"].nunique()) for level, frame in frames.items()},
        "censoring": {
            "mun_total_exact_cells": sum(s["mun_total_exact"] for s in monthly_stats),
            "mun_total_lower_bound_cells": sum(s["mun_total_lower_bound"] for s in monthly_stats),
            "mun_lt5_omitted_by_regime": {
                r: sum(s["mun_lt5_by_regime"][r] for s in monthly_stats) for r in COMPONENT_REGIMES
            },
            "prov_derived_from_national_cells": sum(s["prov_derived_from_national"] for s in monthly_stats),
            "unmapped_municipality_codes": unknown_muns,
        },
        "checks": checks,
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s (%s)", folder, counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TGSS monthly Social Security affiliates by municipality and regime.")
    parser.add_argument("--refresh", action="store_true", help="Re-download raw Excel files even if cached.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
