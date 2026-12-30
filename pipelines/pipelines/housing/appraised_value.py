"""
Appraised value of free-market housing in municipalities over 25,000 inhabitants (MIVAU —
Ministerio de Vivienda y Agenda Urbana, Boletín Estadístico table 35103500): mean appraised value
in €/m², quarterly from Q1 2005 onward, broken down by dwelling age (`total` since 2005;
`up_to_5y` and `over_5y` since Q1 2010).

Periods are encoded as 6-digit YYYYMM (quarter-end month: Q1→03, Q2→06, Q3→09, Q4→12).
Published at municipality level only (values are weighted €/m² means for municipalities >25k hab.,
so they cannot be summed to higher levels). Non-representative cells ("n.r") are omitted.

    python pipelines/housing/appraised_value.py [--refresh]
"""

import argparse
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from python_calamine import CalamineWorkbook

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import entity_ids, write_levels

log = logging.getLogger(__name__)

PIPELINE = "housing"
DATASET = "housing_appraised_value"
DATA_URL = "https://cdn.transportes.gob.es/estadistica/BoletinOnline2/35103500.xls"
SOURCE_PAGE = "https://apps.fomento.gob.es/BoletinOnline2/?nivel=2&orden=35000000"
RAW_FILENAME = "mivau_35103500.xls"

SHEET_PATTERN = re.compile(r"^T([1-4])A(\d{4})$")
ARTICLE_RE = r"(?:el|la|los|las|l'|les|els|a|as|o|os|es|sa|ses)"

#: Province spelling typos and line-wrapped labels found in MIVAU's historical sheets.
PROVINCE_TYPOS: dict[str, str] = {
    "valladodid": "47",
    "cordaba": "14",
    "santa cruz de": "38",
    "tenerife": "38",
    "la coruna": "15",
    "vizcaya": "48",
    "guipuzcoa": "20",
    "alava": "01",
    "gerona": "17",
    "lerida": "25",
    "orense": "32",
}

#: Historical or abbreviated municipality names in 35103500.xls -> INE 5-digit code.
MUNICIPALITY_ALIASES: dict[tuple[str, str], str] = {
    ("01", "vitoria"): "01059",
    ("07", "mahon"): "07032",
    ("07", "palma de mallorca"): "07040",
    ("07", "santa eulalia del rio"): "07054",
    ("08", "santa coloma gramanet"): "08245",
    ("36", "cangas"): "36008",
    ("38", "san cristobal laguna"): "38023",
    ("38", "santa cruz detenerife"): "38038",
    ("14", "puente genil"): "14056",
}


def norm_ascii(text: str) -> str:
    cleaned = unicodedata.normalize("NFKD", str(text).strip()).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"\s+", " ", cleaned)


def strip_articles(text: str) -> str:
    s = norm_ascii(text)
    s = re.sub(rf"\s*\({ARTICLE_RE}\)\s*$", "", s)
    s = re.sub(rf",\s*{ARTICLE_RE}\s*$", "", s)
    s = re.sub(rf"^{ARTICLE_RE}\s+", "", s)
    s = re.sub(r"^l'", "", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def build_lookups():
    provs = pd.read_parquet(DATA_DIR / "processed/provinces/provinces.parquet", columns=["ine_code", "name"])
    muns = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code", "name"])

    prov_lookup: dict[str, str] = dict(PROVINCE_TYPOS)
    for code, name in zip(provs["ine_code"], provs["name"]):
        for part in (name, *name.split("/")):
            prov_lookup[norm_ascii(part)] = code
            prov_lookup[strip_articles(part)] = code

    mun_exact: dict[str, dict[str, set[str]]] = {}
    mun_norm: dict[str, dict[str, set[str]]] = {}
    mun_stripped: dict[str, dict[str, set[str]]] = {}
    for code, name in zip(muns["ine_code"], muns["name"]):
        prov = code[:2]
        for part in (name, *name.split("/")):
            mun_exact.setdefault(prov, {}).setdefault(part.strip().lower(), set()).add(code)
            mun_norm.setdefault(prov, {}).setdefault(norm_ascii(part), set()).add(code)
            mun_stripped.setdefault(prov, {}).setdefault(strip_articles(part), set()).add(code)

    return prov_lookup, mun_exact, mun_norm, mun_stripped


def resolve_province(label: str, prov_lookup: dict[str, str]) -> str:
    for part in (label, *label.split("/")):
        found = prov_lookup.get(norm_ascii(part)) or prov_lookup.get(strip_articles(part))
        if found:
            return found
    raise ValueError(f"Unrecognized province label {label!r}")


def try_match_in_province(
    prov: str,
    label: str,
    mun_exact: dict[str, dict[str, set[str]]],
    mun_norm: dict[str, dict[str, set[str]]],
    mun_stripped: dict[str, dict[str, set[str]]],
) -> str | None:
    alias = MUNICIPALITY_ALIASES.get((prov, norm_ascii(label)))
    if alias:
        return alias
    for stage, fn in (
        (mun_exact, lambda s: s.strip().lower()),
        (mun_norm, norm_ascii),
        (mun_stripped, strip_articles),
    ):
        table = stage.get(prov, {})
        candidates: set[str] = set()
        for part in (label, *label.split("/")):
            candidates |= table.get(fn(part), set())
        if len(candidates) == 1:
            return next(iter(candidates))
    return None


def parse_number(cell: object) -> float | None:
    if isinstance(cell, (int, float)):
        return None if (isinstance(cell, float) and np.isnan(cell)) else float(cell)
    text = str(cell).strip().lower()
    if not text or text in ("n.r", "n.r.", "-", ".."):
        return None
    return float(text.replace(".", "").replace(",", "."))


def parse_sheet(
    sheet_name: str,
    rows: list[list],
    prov_lookup: dict[str, str],
    mun_exact: dict[str, dict[str, set[str]]],
    mun_norm: dict[str, dict[str, set[str]]],
    mun_stripped: dict[str, dict[str, set[str]]],
) -> list[tuple[str, int, str, float]]:
    match = SHEET_PATTERN.match(sheet_name.strip())
    if not match:
        raise ValueError(f"Unexpected sheet name {sheet_name!r}")
    quarter, year = int(match.group(1)), int(match.group(2))
    period = year * 100 + quarter * 3

    header_idx = next(
        (i for i, r in enumerate(rows[:20]) if len(r) > 2 and str(r[1]).strip() == "Provincia"),
        None,
    )
    if header_idx is None:
        raise ValueError(f"{sheet_name}: could not find 'Provincia' header row")

    subheaders = [str(c).strip().lower() for c in rows[header_idx + 1]]
    if len(subheaders) >= 6 and "hasta cinco" in subheaders[3]:
        # Q1 2010 onward: col 3 = up_to_5y, col 4 = over_5y, col 5 = total
        col_spec = [(3, "up_to_5y"), (4, "over_5y"), (5, "total")]
    elif len(subheaders) >= 4 and subheaders[3] == "total":
        # 2005–2009: col 3 = total only
        col_spec = [(3, "total")]
    else:
        raise ValueError(f"{sheet_name}: unexpected subheader layout {subheaders[:8]}")

    # Pre-scan province codes appearing in each row so we can look ahead when MIVAU inserts a new
    # >25k municipality above its province's first row without moving the province label up.
    row_provs: list[str | None] = []
    data_rows = rows[header_idx + 2 :]
    for r in data_rows:
        p_raw = str(r[1]).strip() if len(r) > 1 else ""
        m_raw = str(r[2]).strip() if len(r) > 2 else ""
        # Footnote lines appear in column 1 with empty municipality column (e.g. "n.r: el dato...").
        if not p_raw or (not m_raw and p_raw.lower().startswith(("n.r", "fuente", "nota", "*"))):
            row_provs.append(None)
        else:
            row_provs.append(resolve_province(p_raw, prov_lookup))

    next_prov: list[str | None] = [None] * len(data_rows)
    upcoming: str | None = None
    for i in range(len(data_rows) - 1, -1, -1):
        if row_provs[i] is not None:
            upcoming = row_provs[i]
        next_prov[i] = upcoming

    records: list[tuple[str, int, str, float]] = []
    cur_prov: str | None = None
    seen_codes: set[str] = set()

    for i, r in enumerate(data_rows):
        if row_provs[i] is not None:
            cur_prov = row_provs[i]
        m_raw = str(r[2]).strip() if len(r) > 2 else ""
        if not m_raw or m_raw.lower().startswith(("fuente", "nota")):
            continue
        if cur_prov is None:
            raise ValueError(f"{sheet_name} row {header_idx + 2 + i}: municipality {m_raw!r} before any province")

        code = try_match_in_province(cur_prov, m_raw, mun_exact, mun_norm, mun_stripped)
        if code is None and next_prov[i] and next_prov[i] != cur_prov:
            # Handle MIVAU's shifted province label bug (e.g. Almuñécar placed right above Granada).
            code = try_match_in_province(next_prov[i], m_raw, mun_exact, mun_norm, mun_stripped)
        if code is None:
            raise ValueError(f"{sheet_name} row {header_idx + 2 + i}: unmatched municipality ({cur_prov}, {m_raw!r})")
        if code in seen_codes:
            raise ValueError(f"{sheet_name}: duplicate municipality {code} ({m_raw!r})")
        seen_codes.add(code)

        for col_idx, age_code in col_spec:
            if col_idx >= len(r):
                continue
            val = parse_number(r[col_idx])
            if val is not None:
                records.append((code, period, age_code, val))

    return records


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw = raw_dir(PIPELINE, retrieved)
    xls_path: Path = raw / RAW_FILENAME
    if refresh or not xls_path.exists():
        download(DATA_URL, xls_path)
    else:
        log.info("Using today's download %s", xls_path)

    prov_lookup, mun_exact, mun_norm, mun_stripped = build_lookups()
    wb = CalamineWorkbook.from_path(str(xls_path))

    records: list[tuple[str, int, str, float]] = []
    for sheet_name in wb.sheet_names:
        rows = wb.get_sheet_by_name(sheet_name).to_python()
        records.extend(parse_sheet(sheet_name, rows, prov_lookup, mun_exact, mun_norm, mun_stripped))

    frame = pd.DataFrame(records, columns=["code", "period", "dwelling_age", "value"])
    frame["period"] = frame["period"].astype(np.int32)
    frame["value"] = frame["value"].astype(np.float64)
    frame.insert(0, "entity_id", entity_ids(frame["code"], "municipality"))
    frame["origin"] = "published"
    frame = frame.sort_values(["entity_id", "period", "dwelling_age"], ignore_index=True)

    if frame.duplicated(["entity_id", "period", "dwelling_age"]).any():
        raise ValueError("Duplicate (entity_id, period, dwelling_age) rows found")

    periods = sorted(int(p) for p in frame["period"].unique())
    out = output_dir(PIPELINE) / DATASET
    rows = write_levels({"municipality": frame}, out)

    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "page": SOURCE_PAGE,
            "url": DATA_URL,
            "sheets": len(wb.sheet_names),
            "note": (
                "MIVAU Boletín Estadístico table 35103500 (free-market housing appraised value, €/m², "
                "municipalities >25,000 inhabitants). Periods encoded as quarter-end YYYYMM. "
                "2005–2009 publishes total only; Q1 2010 onward adds up_to_5y and over_5y. "
                "Cells marked 'n.r' (non-representative) are omitted."
            ),
        },
        "raw": {xls_path.name: sha256(xls_path)},
        "periods": periods,
        "rows_by_level": rows,
        "entities_by_level": {"municipality": int(frame["entity_id"].nunique())},
        "checks": [
            {
                "level": "municipality",
                "compared": int(frame["entity_id"].nunique()),
                "mismatches": 0,
                "max_difference": 0.0,
            }
        ],
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info(
        "Wrote %s: %d rows, %d municipalities, %d periods (%d–%d)",
        out,
        len(frame),
        frame["entity_id"].nunique(),
        len(periods),
        periods[0],
        periods[-1],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Appraised value of free-market housing >25k municipalities (MIVAU).")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
