"""
Municipal geography from IGN's Información Geográfica de Referencia: Poblaciones
(spaign_IGR_Poblaciones, aligned with NGMEP and INE's Nomenclátor de Unidades Poblacionales),
downloaded directly via IGN's open OGC API Features (`api-features.ign.es`):

- `altitude_m`: altitude of the municipal capital in meters above sea level (municipality level).
- `population_nuclei`: count of INE population nuclei (`nuc`) per municipality (additive, rolled up
  to province, autonomous community and Spain).
- `singular_entities`: count of distinct INE singular population entities (`entidades singulares`,
  9-digit INE code `codine[:9]`) across `nuc` and `opob` per municipality (additive, rolled up to
  province, autonomous community and Spain).

    python pipelines/territory_indicators/ngmep.py [--refresh]
"""

import argparse
import json
import logging
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import requests

from common.download import sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import entity_ids, rollup, write_levels

log = logging.getLogger(__name__)

PIPELINE = "territory_indicators"
DATASET = "ngmep_geography"
PERIOD = 2025
API_BASE = "https://api-features.ign.es/collections"
PAGE_LIMIT = 5000
MAX_WORKERS = 6


def _normalize_name(text: str | None) -> str:
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    return " ".join(norm.lower().strip().split())


def _name_variants(mun_name: str) -> set[str]:
    """Splits bilingual official names ('Alacant/Alicante') into normalized match candidates."""
    variants = {_normalize_name(mun_name)}
    for part in str(mun_name).split("/"):
        cleaned = _normalize_name(part)
        if cleaned:
            variants.add(cleaned)
    return variants


def _fetch_page(collection: str, offset: int) -> list[dict]:
    url = f"{API_BASE}/{collection}/items"
    params = {"f": "json", "skipGeometry": "true", "limit": PAGE_LIMIT, "offset": offset}
    for attempt in range(4):
        try:
            response = requests.get(url, params=params, timeout=(20, 60))
            response.raise_for_status()
            return [feat["properties"] for feat in response.json().get("features", [])]
        except Exception as exc:
            if attempt == 3:
                raise
            wait = 1.5 * (attempt + 1)
            log.warning("Retry %d for %s offset=%d after error: %s", attempt + 1, collection, offset, exc)
            time.sleep(wait)
    return []


def fetch_collection(collection: str, target: Path, refresh: bool) -> pd.DataFrame:
    """Downloads all feature properties of an IGN OGC API Features collection to a cached CSV.gz."""
    if not refresh and target.exists():
        log.info("Using cached %s", target)
        return pd.read_csv(target, dtype=str)

    probe = requests.get(
        f"{API_BASE}/{collection}/items",
        params={"f": "json", "skipGeometry": "true", "limit": 1},
        timeout=(20, 30),
    )
    probe.raise_for_status()
    total = int(probe.json()["numberMatched"])
    log.info("Fetching %s: %d features from %s", collection, total, API_BASE)

    offsets = list(range(0, total, PAGE_LIMIT))
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        pages = list(executor.map(lambda off: _fetch_page(collection, off), offsets))
    rows = [prop for page in pages for prop in page]
    if len(rows) != total:
        log.warning("%s: expected %d features, received %d", collection, total, len(rows))

    df = pd.DataFrame(rows)
    partial = target.with_suffix(target.suffix + ".part")
    df.to_csv(partial, index=False, compression="gzip")
    partial.rename(target)
    log.info("Saved %s (%d rows, %.1f MB)", target, len(df), target.stat().st_size / 1e6)
    return pd.read_csv(target, dtype=str)


def _pick_capital_row(candidates: pd.DataFrame, mun_name: str) -> pd.Series:
    """Deterministic tie-breaker when a municipality has >1 capital or unflagged nuclei."""
    variants = _name_variants(mun_name)
    scored = candidates.copy()
    scored["_name_match"] = scored["nombre"].map(lambda n: 1 if _normalize_name(n) in variants else 0)
    scored["_hab"] = pd.to_numeric(scored["habitantes"], errors="coerce").fillna(-1.0)
    scored["_codine"] = scored["codine"].fillna("99999999999")
    scored = scored.sort_values(["_name_match", "_hab", "_codine"], ascending=[False, False, True])
    return scored.iloc[0]


def compute_indicators(nuc: pd.DataFrame, opob: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    muns = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code", "name"])
    mun_names = dict(zip(muns["ine_code"], muns["name"]))
    expected = set(muns["ine_code"])

    nuc = nuc.copy()
    nuc["mun"] = nuc["codine"].fillna("").str.strip().str[:5]
    nuc["altitud_num"] = pd.to_numeric(nuc["altitud"], errors="coerce")
    nuc["is_cap"] = nuc["capital"].fillna("").str.len().eq(6) & nuc["capital"].fillna("").str[3].eq("1")

    opob = opob.copy()
    opob["mun"] = opob["codine"].fillna("").str.strip().str[:5]
    opob["altitud_num"] = pd.to_numeric(opob["altitud"], errors="coerce")
    opob["is_cap"] = opob["capital"].fillna("").str.len().eq(6) & opob["capital"].fillna("").str[3].eq("1")

    # 1. Municipal capital altitude (m.s.n.m.)
    nuc_caps_by_mun = {k: g for k, g in nuc[nuc["is_cap"] & nuc["altitud_num"].notna()].groupby("mun")}
    opob_caps_by_mun = {k: g for k, g in opob[opob["is_cap"] & opob["altitud_num"].notna()].groupby("mun")}
    nuc_by_mun = {k: g for k, g in nuc[nuc["altitud_num"].notna()].groupby("mun")}
    opob_by_mun = {k: g for k, g in opob[opob["altitud_num"].notna()].groupby("mun")}

    altitudes: dict[str, float] = {}
    alt_sources = {"nuc_capital": 0, "opob_capital": 0, "nuc_fallback": 0, "opob_fallback": 0}
    fallback_muns: list[str] = []

    for code in sorted(expected):
        name = mun_names[code]
        if code in nuc_caps_by_mun:
            row = _pick_capital_row(nuc_caps_by_mun[code], name)
            altitudes[code] = round(float(row["altitud_num"]), 1)
            alt_sources["nuc_capital"] += 1
        elif code in opob_caps_by_mun:
            row = _pick_capital_row(opob_caps_by_mun[code], name)
            altitudes[code] = round(float(row["altitud_num"]), 1)
            alt_sources["opob_capital"] += 1
        elif code in nuc_by_mun:
            row = _pick_capital_row(nuc_by_mun[code], name)
            altitudes[code] = round(float(row["altitud_num"]), 1)
            alt_sources["nuc_fallback"] += 1
            fallback_muns.append(code)
        elif code in opob_by_mun:
            cand = opob_by_mun[code]
            variants = _name_variants(name)
            matched = cand[cand["nombre"].map(lambda n: _normalize_name(n) in variants)]
            if len(matched):
                altitudes[code] = round(float(matched["altitud_num"].median()), 1)
            else:
                altitudes[code] = round(float(cand["altitud_num"].median()), 1)
            alt_sources["opob_fallback"] += 1
            fallback_muns.append(code)
        else:
            raise ValueError(f"Municipality {code} ({name}) has no altitude in IGN nuc or opob")

    # 2. Count of official INE population nuclei (`nuc`) per municipality
    nuc_valid = nuc[nuc["mun"].isin(expected)]
    nuclei_counts = nuc_valid.groupby("mun").size().reindex(sorted(expected), fill_value=0)

    # 3. Count of distinct INE singular population entities (`codine[:9]`, excluding `0000` non-INE codes)
    combined_codes = pd.concat(
        [
            nuc.loc[nuc["mun"].isin(expected), ["mun", "codine"]],
            opob.loc[opob["mun"].isin(expected), ["mun", "codine"]],
        ],
        ignore_index=True,
    )
    valid_es = combined_codes[
        combined_codes["codine"].fillna("").str.fullmatch(r"\d{11}")
        & combined_codes["codine"].fillna("").str[5:9].ne("0000")
    ].copy()
    valid_es["es_code"] = valid_es["codine"].str[:9]
    singular_counts = valid_es.groupby("mun")["es_code"].nunique().reindex(sorted(expected), fill_value=0)

    # Every Spanish municipality has at least 1 singular entity; verify if any purely disseminated
    # municipality only had `000000` codines in opob.
    zero_es = singular_counts[singular_counts == 0].index.tolist()
    if zero_es:
        log.warning("Municipalities with 0 explicit INE singular entity codes in IGN IGR Poblaciones: %s", zero_es)

    codes_sorted = sorted(expected)
    wide = pd.DataFrame(
        {
            "code": codes_sorted,
            "altitude_m": [altitudes[c] for c in codes_sorted],
            "population_nuclei": nuclei_counts.loc[codes_sorted].astype(float).values,
            "singular_entities": singular_counts.loc[codes_sorted].astype(float).values,
        }
    )

    long = wide.melt(
        id_vars="code",
        value_vars=["altitude_m", "population_nuclei", "singular_entities"],
        var_name="geography_indicator",
        value_name="value",
    )
    long["period"] = PERIOD

    summary = {
        "municipalities": len(codes_sorted),
        "nuc_features": int(len(nuc)),
        "opob_features": int(len(opob)),
        "altitude_sources": alt_sources,
        "altitude_unflagged_municipalities": fallback_muns,
        "altitude_m_min": float(wide["altitude_m"].min()),
        "altitude_m_max": float(wide["altitude_m"].max()),
        "altitude_m_median": round(float(wide["altitude_m"].median()), 1),
        "total_population_nuclei": int(wide["population_nuclei"].sum()),
        "municipalities_without_nuclei": int((wide["population_nuclei"] == 0).sum()),
        "total_singular_entities": int(wide["singular_entities"].sum()),
        "municipalities_with_zero_singular_code": zero_es,
        "max_feature_date": max(
            str(nuc["fecha"].dropna().max()),
            str(opob["fecha"].dropna().max()),
        ),
    }
    return long, summary


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw_folder = raw_dir(PIPELINE, retrieved)
    nuc_path = raw_folder / "ign_igr_poblaciones_nuc.csv.gz"
    opob_path = raw_folder / "ign_igr_poblaciones_opob.csv.gz"

    nuc = fetch_collection("nuc", nuc_path, refresh)
    opob = fetch_collection("opob", opob_path, refresh)

    long, summary = compute_indicators(nuc, opob)

    # Municipality level keeps all 3 indicators.
    mun = long[["code", "period", "geography_indicator", "value"]].copy()
    mun.insert(0, "entity_id", entity_ids(mun["code"], "municipality"))
    mun["origin"] = "published"
    mun = mun.sort_values(["entity_id", "period", "geography_indicator"], ignore_index=True)

    # Roll up additive counts (`population_nuclei`, `singular_entities`) to province, CCAA, country.
    additive = long[long["geography_indicator"].isin(["population_nuclei", "singular_entities"])][
        ["code", "period", "geography_indicator", "value"]
    ]
    rolled = rollup(additive, base_level="municipality", dimensions=["geography_indicator"])
    frames = {"municipality": mun}
    for level in ("province", "autonomous_community", "country"):
        frames[level] = rolled[level]

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)
    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "kind": "ogc_api_features",
            "url": f"{API_BASE}/nuc",
            "collections": [f"{API_BASE}/nuc", f"{API_BASE}/opob"],
            "metadata_id": "spaign_IGR_Poblaciones",
        },
        "raw": {
            nuc_path.name: {"bytes": nuc_path.stat().st_size, "sha256": sha256(nuc_path)},
            opob_path.name: {"bytes": opob_path.stat().st_size, "sha256": sha256(opob_path)},
        },
        "periods": [PERIOD],
        "rows_by_level": rows,
        "summary": summary,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s: %s (summary: %s)", out, rows, summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="IGN IGR Poblaciones / NGMEP municipal geography indicators.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
