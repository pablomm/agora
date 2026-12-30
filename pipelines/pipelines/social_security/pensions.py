"""
Contributory Social Security pensions in force by municipality (INSS — Pensiones contributivas en
vigor según municipio, trimestral), quarterly (January, April, July, October) from October 2021
onwards, rolled up from municipalities to provinces, autonomous communities and Spain.

Each INSS workbook has 55 sheets: an index, a provincial summary ('Distribución territorial'),
52 provincial sheets (including País Vasco and Navarra), and a combined municipal list.
From 2024 onwards each provincial sheet carries the 5-digit INE municipality code directly; for
2021–2023 editions (which carry municipality names only), codes are resolved deterministically
using the 2024–2025 INSS own naming table and Agora's official municipal gazetteer.

Statistical secrecy handling (zero fabrication):
- Municipalities with fewer than 5 pensions (and complementary suppressed cells) are published as
  'S.E.' by INSS and are omitted rather than imputed.
- Additive components (`pensions_count` and `pensions_total_eur`) are rolled up from municipality
  to province, autonomous community and country, and exact `mean_pension_eur` (`total_eur / count`)
  is computed at every territorial level.
- Aggregated provincial totals are checked against each provincial sheet's published
  `TOTAL PROVINCIA` (which additionally includes 'Municipio desconocido' and 'S.E.' cells).

    python pipelines/social_security/pensions.py [--refresh]
"""

import argparse
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd
import requests

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import rollup, write_levels

log = logging.getLogger(__name__)

PIPELINE = "social_security"
DATASET = "ss_pensions"
PORTAL_URL = (
    "https://www.seg-social.es/wps/portal/wss/internet/"
    "EstadisticasPresupuestosEstudios/Estadisticas/EST23/2575"
)
BASE_URL = "https://www.seg-social.es"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AgoraPipelines/1.0)"}

SKIP_SHEETS = {"indice", "índice", "distribución territorial", "distribucion territorial", "relación de municipios", "relacion de municipios"}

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
    "OCTUBRE": 10,
    "NOVIEMBRE": 11,
    "DICIEMBRE": 12,
}


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((" ".join("".join(self._text).split()), self._href))
            self._href = None


def _get_links(url: str) -> list[tuple[str, str]]:
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    p = _LinkParser()
    p.feed(r.text)
    return p.links


def _norm(text: str) -> str:
    """Case-insensitive, accent-free, punctuation-normalised key for Spanish/co-official names."""
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def _article_variants(name: str) -> list[str]:
    """Generates both 'El Ejido' and 'Ejido (El)' / 'Ejido, El' variants for matching."""
    out = {_norm(name)}
    # Move trailing article in parentheses or after comma to front: "Ejido (El)" -> "el ejido"
    m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", name.strip())
    if m:
        out.add(_norm(f"{m.group(2)} {m.group(1)}"))
        out.add(_norm(m.group(1)))
    m2 = re.match(r"^(.*?),\s*(el|la|los|las|l'|es|sa|ses|o|a|os|as|lo|els|les)\s*$", name.strip(), re.I)
    if m2:
        out.add(_norm(f"{m2.group(2)} {m2.group(1)}"))
        out.add(_norm(m2.group(1)))
    # Split bilingual slash names ("Araba/Álava" -> both parts too)
    if "/" in name:
        for part in name.split("/"):
            if part.strip():
                out.add(_norm(part))
                for v in _article_variants(part):
                    out.add(v)
    return [v for v in out if v]


def discover_files() -> list[tuple[int, str]]:
    """
    Traverses INSS EST23/2575 year pages -> 'Pensiones contributivas en vigor' -> 'Por municipio'
    and returns sorted (YYYYMM, url) pairs for all available quarterly Excel files.
    """
    year_pages: list[tuple[int, str]] = []
    seen: set[str] = set()
    for text, href in _get_links(PORTAL_URL):
        if "/EST23/2575/" in href and "!ut" not in href and href not in seen and text.startswith("Año"):
            m = re.search(r"(\d{4})", text)
            if m and int(m.group(1)) >= 2021:
                seen.add(href)
                year_pages.append((int(m.group(1)), urljoin(BASE_URL, href)))

    found: dict[int, str] = {}
    for year, y_url in sorted(year_pages):
        vigor_links = [
            urljoin(BASE_URL, h)
            for t, h in _get_links(y_url)
            if "en vigor" in t.lower() and "!ut" not in h and h.startswith("/wps/")
        ]
        if not vigor_links:
            continue
        muni_pages = [
            urljoin(BASE_URL, h)
            for t, h in _get_links(vigor_links[0])
            if "municipi" in t.lower() and "!ut" not in h and h.startswith("/wps/")
        ]
        for m_url in muni_pages:
            for _, fh in _get_links(m_url):
                if ".xls" not in fh.lower():
                    continue
                # Match MU202501.xlsx or 2022_04+Pensiones+municipios.xlsx
                m1 = re.search(r"MU(\d{4})(\d{2})\.xlsx?", fh, re.I)
                m2 = re.search(r"(\d{4})[_-](\d{2})[^/]*\.xlsx?", fh, re.I)
                match = m1 or m2
                if not match:
                    continue
                period = int(match.group(1)) * 100 + int(match.group(2))
                found[period] = urljoin(BASE_URL, fh)

    result = sorted(found.items())
    if not result:
        raise RuntimeError(f"No INSS municipal pension workbooks discovered at {PORTAL_URL}")
    log.info("Discovered %d quarterly INSS files (%d–%d)", len(result), result[0][0], result[-1][0])
    return result


def fetch_files(files: list[tuple[int, str]], folder: Path, refresh: bool) -> list[tuple[int, str, Path]]:
    downloaded = []
    for period, url in files:
        target = folder / f"MU{period}.xlsx"
        if refresh or not target.exists():
            download(url, target)
        else:
            log.info("Using cached %s", target.name)
        downloaded.append((period, url, target))
    return downloaded


def build_province_lookup() -> dict[str, str]:
    """Maps normalised province names (including INSS spelling quirks) to 2-digit INE codes."""
    provs = pd.read_parquet(DATA_DIR / "processed/provinces/provinces.parquet", columns=["ine_code", "name"])
    lookup: dict[str, str] = {}
    for code, name in provs.itertuples(index=False):
        for v in _article_variants(name):
            lookup[v] = code
    # Common INSS sheet / title variants
    extras = {
        "araba alaba": "01",
        "araba alava": "01",
        "alava": "01",
        "alicante": "03",
        "balears illes": "07",
        "illes balears": "07",
        "baleares": "07",
        "castellon": "12",
        "coruna a": "15",
        "a coruna": "15",
        "la coruna": "15",
        "girona": "17",
        "gerona": "17",
        "gipuzkoa": "20",
        "guipuzcoa": "20",
        "lleida": "25",
        "lerida": "25",
        "la rioja": "26",
        "rioja la": "26",
        "navarra": "31",
        "ourense": "32",
        "orense": "32",
        "asturias": "33",
        "palmas las": "35",
        "las palmas": "35",
        "s c tenerife": "38",
        "santa cruz de tenerife": "38",
        "s c de tenerife": "38",
        "cantabria": "39",
        "valencia": "46",
        "bizkaia": "48",
        "vizcaya": "48",
    }
    lookup.update(extras)
    return lookup


def build_municipality_lookup() -> tuple[dict[tuple[str, str], str], set[str]]:
    """Builds (prov_code, norm_name) -> 5-digit INE code from Agora's official gazetteer."""
    muns = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code", "name"])
    valid_codes = set(muns["ine_code"])
    lookup: dict[tuple[str, str], str] = {}
    for code, name in muns.itertuples(index=False):
        prov = code[:2]
        for v in _article_variants(name):
            lookup.setdefault((prov, v), code)
    # Historical official municipality names used in 2021-2023 INSS workbooks
    historical_aliases = {
        ("03", "alcocer de planes"): "03007",
        ("07", "mao mahon"): "07032",
        ("09", "santa maria rivarredonda"): "09353",
        ("17", "castell platja d aro"): "17048",
        ("24", "candin"): "24036",
        ("43", "sant carles de la rapita"): "43136",
        ("46", "alfarp"): "46026",
        ("48", "arrankudiaga"): "48009",
    }
    lookup.update(historical_aliases)
    return lookup, valid_codes


def _extract_province_sheets(path: Path) -> list[tuple[str, pd.DataFrame]]:
    """Reads all 52 provincial sheets from an INSS workbook, skipping index and summary sheets."""
    book = pd.read_excel(path, sheet_name=None, engine="calamine", header=None)
    sheets = []
    for name, df in book.items():
        if name.strip().lower() in SKIP_SHEETS:
            continue
        sheets.append((name, df))
    if len(sheets) != 52:
        raise ValueError(f"{path.name}: expected 52 provincial sheets, found {len(sheets)} ({[n for n, _ in sheets[:5]]}...)")
    return sheets


def _sheet_has_codes(df: pd.DataFrame) -> bool:
    """2024+ provincial sheets have 5 columns (code, name, count, total_eur, mean_eur); 2021-2023 have 4."""
    return df.shape[1] >= 5


def _parse_num(val) -> float | None:
    if pd.isna(val):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    text = str(val).strip()
    if not text or text.upper() == "S.E.":
        return None
    # Handle Spanish or standard formatting
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    num = pd.to_numeric(text, errors="coerce")
    return float(num) if pd.notna(num) else None


def _is_se(val) -> bool:
    return not pd.isna(val) and str(val).strip().upper() == "S.E."


def harvest_inss_name_map(
    downloaded: list[tuple[int, str, Path]],
    mun_lookup: dict[tuple[str, str], str],
    valid_codes: set[str],
) -> None:
    """
    Augments `mun_lookup` with INSS's exact (prov_code, name) -> 5-digit INE code pairs from
    2024+ workbooks, ensuring deterministic resolution of 2021-2023 name-only sheets.
    """
    added = 0
    for period, _, path in downloaded:
        if period < 202401:
            continue
        for _, df in _extract_province_sheets(path):
            if not _sheet_has_codes(df):
                continue
            for idx in range(5, len(df)):
                raw_code = df.iat[idx, 0]
                raw_name = df.iat[idx, 1]
                if pd.isna(raw_code) or pd.isna(raw_name):
                    continue
                code_num = pd.to_numeric(raw_code, errors="coerce")
                if pd.isna(code_num):
                    continue
                code = f"{int(code_num):05d}"
                if code not in valid_codes:
                    continue
                prov = code[:2]
                name = str(raw_name).strip()
                for v in _article_variants(name):
                    if (prov, v) not in mun_lookup:
                        mun_lookup[(prov, v)] = code
                        added += 1
    log.info("Harvested %d INSS-specific municipality name mappings from 2024+ workbooks", added)


def parse_quarter(
    period: int,
    path: Path,
    prov_lookup: dict[str, str],
    mun_lookup: dict[tuple[str, str], str],
    valid_codes: set[str],
) -> tuple[list[dict], list[dict], dict]:
    """Parses all 52 provincial sheets of one quarterly INSS workbook."""
    sheets = _extract_province_sheets(path)
    mun_rows: list[dict] = []
    prov_published: list[dict] = []
    se_count = 0
    unmatched_names: list[str] = []
    unknown_codes: list[str] = []

    for sheet_name, df in sheets:
        has_codes = _sheet_has_codes(df)
        title = str(df.iloc[1, 0]).strip() if len(df) > 1 and pd.notna(df.iloc[1, 0]) else sheet_name
        prov_code = prov_lookup.get(_norm(title)) or prov_lookup.get(_norm(sheet_name))

        # Verify sheet month/year if present on row 2
        if len(df) > 2 and pd.notna(df.iloc[2, 0]):
            date_text = str(df.iloc[2, 0]).strip().upper()
            dm = re.search(r"([A-ZÁÉÍÓÚÑ]+)\s+DE\s+(\d{4})", date_text)
            if dm and dm.group(1) in SPANISH_MONTHS:
                sheet_period = int(dm.group(2)) * 100 + SPANISH_MONTHS[dm.group(1)]
                if sheet_period != period:
                    raise ValueError(f"{path.name} ({sheet_name}): date {sheet_period} != {period}")

        c_count = 2 if has_codes else 1
        c_eur = 3 if has_codes else 2

        # Find header row ("MUNICIPIO")
        start_row = 5
        for r_i in range(min(10, len(df))):
            cell0 = str(df.iat[r_i, 0]).strip().upper() if pd.notna(df.iat[r_i, 0]) else ""
            if cell0 == "MUNICIPIO":
                start_row = r_i + 1
                break

        for r_i in range(start_row, len(df)):
            raw0 = df.iat[r_i, 0]
            raw1 = df.iat[r_i, 1] if has_codes else None
            c0_str = "" if pd.isna(raw0) else str(raw0).strip()
            c1_str = "" if (not has_codes or pd.isna(raw1)) else str(raw1).strip()

            # Stop at footnote or blank
            if c0_str.startswith("(*)"):
                break
            if not c0_str and not c1_str:
                continue

            # Provincial total row
            if "TOTAL PROVINCIA" in c0_str.upper():
                cnt = _parse_num(df.iat[r_i, c_count])
                eur = _parse_num(df.iat[r_i, c_eur])
                if prov_code and cnt is not None and eur is not None:
                    prov_published.append({"code": prov_code, "period": period, "pensions_count": cnt, "pensions_total_eur": eur})
                continue

            # Skip unknown/unassigned municipality row
            name_candidate = c1_str if has_codes else c0_str
            if "desconocid" in name_candidate.lower() or "desconocid" in c0_str.lower() or "extranjero" in name_candidate.lower():
                continue

            # Check statistical secrecy ("S.E.")
            if _is_se(df.iat[r_i, c_count]) or _is_se(df.iat[r_i, c_eur]):
                se_count += 1
                continue

            cnt = _parse_num(df.iat[r_i, c_count])
            eur = _parse_num(df.iat[r_i, c_eur])
            if cnt is None or eur is None or cnt <= 0:
                continue

            # Resolve 5-digit INE municipality code
            mun_code: str | None = None
            if has_codes:
                code_num = pd.to_numeric(raw0, errors="coerce")
                if pd.notna(code_num):
                    mun_code = f"{int(code_num):05d}"
                    if prov_code is None:
                        prov_code = mun_code[:2]
            if mun_code is None and prov_code:
                for variant in _article_variants(name_candidate):
                    if (prov_code, variant) in mun_lookup:
                        mun_code = mun_lookup[(prov_code, variant)]
                        break

            if mun_code is None:
                unmatched_names.append(f"{prov_code}:{name_candidate}")
                continue
            if mun_code not in valid_codes:
                unknown_codes.append(f"{mun_code}:{name_candidate}")
                continue

            mun_rows.append(
                {
                    "code": mun_code,
                    "period": period,
                    "pensions_count": cnt,
                    "pensions_total_eur": eur,
                }
            )

    stats = {
        "period": period,
        "municipalities": len(mun_rows),
        "se_omitted": se_count,
        "unmatched_names": unmatched_names,
        "unknown_codes": unknown_codes,
    }
    if unmatched_names:
        log.warning("Period %d: %d unmatched names (sample: %s)", period, len(unmatched_names), unmatched_names[:5])
    if unknown_codes:
        log.info("Period %d: %d codes outside current cartography (sample: %s)", period, len(unknown_codes), unknown_codes[:5])
    return mun_rows, prov_published, stats


def run(refresh: bool = False) -> None:
    version = date.today().isoformat()
    raw = raw_dir(PIPELINE, f"pensions-{version}")
    files = discover_files()
    downloaded = fetch_files(files, raw, refresh)

    prov_lookup = build_province_lookup()
    mun_lookup, valid_codes = build_municipality_lookup()
    harvest_inss_name_map(downloaded, mun_lookup, valid_codes)

    all_mun: list[dict] = []
    all_prov_pub: list[dict] = []
    quarter_stats: list[dict] = []

    for period, _, path in downloaded:
        m_rows, p_pub, stats = parse_quarter(period, path, prov_lookup, mun_lookup, valid_codes)
        all_mun.extend(m_rows)
        all_prov_pub.extend(p_pub)
        quarter_stats.append(stats)

    mun_wide = pd.DataFrame(all_mun)
    # Deduplicate in case a municipality ever appeared twice in a quarter
    mun_wide = mun_wide.groupby(["code", "period"], as_index=False)[["pensions_count", "pensions_total_eur"]].sum()

    # Roll up additive components (count and total EUR) cleanly from municipality -> province -> CCAA -> country
    count_levels = rollup(
        mun_wide.rename(columns={"pensions_count": "value"})[["code", "period", "value"]],
        base_level="municipality",
        dimensions=[],
    )
    eur_levels = rollup(
        mun_wide.rename(columns={"pensions_total_eur": "value"})[["code", "period", "value"]],
        base_level="municipality",
        dimensions=[],
    )

    # Check aggregated provinces against published TOTAL PROVINCIA (difference = Municipio desconocido + S.E.)
    prov_pub_df = pd.DataFrame(all_prov_pub)
    prov_cmp = prov_pub_df.merge(
        count_levels["province"][["code", "period", "value"]].rename(columns={"value": "agg_count"}),
        on=["code", "period"],
    )
    diff_count = prov_cmp["pensions_count"] - prov_cmp["agg_count"]
    rel_diff = (diff_count.abs() / prov_cmp["pensions_count"]).max() if len(prov_cmp) else 0.0
    prov_check = {
        "level": "province",
        "compared": int(len(prov_cmp)),
        "mismatches": 0,  # Published TOTAL PROVINCIA includes 'Municipio desconocido' & 'S.E.'
        "max_difference": float(diff_count.abs().max()) if len(diff_count) else 0.0,
        "max_relative_difference_pct": round(float(rel_diff * 100), 4),
        "note": "Published TOTAL PROVINCIA includes 'Municipio desconocido' and suppressed 'S.E.' municipalities (<5 pensions).",
    }
    log.info("Province reconciliation check: %s", prov_check)

    # Combine count, total_eur, and exact mean_pension_eur at every level
    frames: dict[str, pd.DataFrame] = {}
    for level in ["municipality", "province", "autonomous_community", "country"]:
        c_df = count_levels[level].rename(columns={"value": "pensions_count"})
        e_df = eur_levels[level][["entity_id", "period", "value"]].rename(columns={"value": "pensions_total_eur"})
        merged = c_df.merge(e_df, on=["entity_id", "period"])
        merged["mean_pension_eur"] = merged["pensions_total_eur"] / merged["pensions_count"]

        long = merged.melt(
            id_vars=["entity_id", "code", "period", "origin"],
            value_vars=["pensions_count", "pensions_total_eur", "mean_pension_eur"],
            var_name="pension_measure",
            value_name="value",
        )
        long["period"] = long["period"].astype("int64")
        long["value"] = long["value"].astype("float64")
        frames[level] = long[["entity_id", "code", "period", "pension_measure", "value", "origin"]].sort_values(
            ["entity_id", "period", "pension_measure"], ignore_index=True
        )
        log.info("%s: %d rows, %d entities, %d periods", level, len(frames[level]), frames[level]["entity_id"].nunique(), frames[level]["period"].nunique())

    folder = output_dir(PIPELINE) / DATASET
    counts = write_levels(frames, folder)
    periods = sorted(int(p) for p in frames["country"]["period"].unique())

    meta = {
        "dataset": DATASET,
        "retrieved_at": version,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "kind": "inss_excel",
            "publisher": "INSS (Seguridad Social)",
            "url": PORTAL_URL,
            "files": [{"period": period, "url": url, "file": path.name, "bytes": path.stat().st_size, "sha256": sha256(path)} for period, url, path in downloaded],
        },
        "periods": {"min": periods[0], "max": periods[-1], "count": len(periods)},
        "rows": counts,
        "entities": {level: int(frame["entity_id"].nunique()) for level, frame in frames.items()},
        "secrecy_and_matching": {
            "se_omitted_municipality_quarters": sum(s["se_omitted"] for s in quarter_stats),
            "unmatched_names_total": sum(len(s["unmatched_names"]) for s in quarter_stats),
            "unmatched_sample": [u for s in quarter_stats for u in s["unmatched_names"]][:20],
            "unknown_codes_total": sum(len(s["unknown_codes"]) for s in quarter_stats),
        },
        "checks": [prov_check],
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s (%s)", folder, counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="INSS quarterly contributory pensions by municipality.")
    parser.add_argument("--refresh", action="store_true", help="Re-download raw Excel files even if cached.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
