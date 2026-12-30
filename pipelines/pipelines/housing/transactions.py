"""
Housing real-estate transactions (MIVAU — Ministerio de Vivienda y Agenda Urbana, Boletín
Estadístico): quarterly count of housing sales by municipality, broken down into total,
free-market (libre), subsidised/protected (protegida / VPO), new (nueva) and second-hand
(segunda mano), from Q1 2004 onward.

Source files (notary deeds published by MIVAU):
- 34010210.xls: total
- 34010220.xls: free (vivienda libre)
- 34010230.xls: protected (vivienda protegida)
- 34010240.xls: new (vivienda nueva)
- 34010250.xls: second_hand (vivienda de segunda mano)

Periods are encoded as 6-digit YYYYMM (quarter-end month: Q1→03, Q2→06, Q3→09, Q4→12).
Municipalities are matched 1-to-1 against Agora's municipality catalogue (8,131 municipalities;
only Usansolo, created in late 2023, is not yet separated by MIVAU) and rolled up to province,
autonomous community, and Spain with `common.rollup.rollup`.

    python pipelines/housing/transactions.py [--refresh]
"""

import argparse
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd
from python_calamine import CalamineWorkbook

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import rollup, write_levels

log = logging.getLogger(__name__)

PIPELINE = "housing"
DATASET = "housing_transactions"
BASE_URL = "https://cdn.transportes.gob.es/estadistica/BoletinOnline2/{table}.xls"
SOURCE_PAGE = "https://apps.fomento.gob.es/BoletinOnline2/?nivel=2&orden=34000000"

TABLES: dict[str, str] = {
    "total": "34010210",
    "free": "34010220",
    "protected": "34010230",
    "new": "34010240",
    "second_hand": "34010250",
}

#: Multi-province autonomous community header rows in MIVAU spreadsheets (no data, reset province).
CCAA_HEADERS = {
    "ANDALUCÍA",
    "ARAGÓN",
    "CANARIAS",
    "CASTILLA Y LEÓN",
    "CASTILLA-LA MANCHA",
    "CATALUÑA",
    "COMUNIDAD VALENCIANA",
    "EXTREMADURA",
    "GALICIA",
    "PAÍS VASCO",
}

#: Single-province autonomous communities whose header row acts as the province separator.
UNIPROVINCIAL_HEADERS = {
    "ASTURIAS (PRINCIPADO DE)": "33",
    "BALEARS (ILLES)": "07",
    "CANTABRIA": "39",
    "MADRID (COMUNIDAD DE)": "28",
    "MURCIA (REGIÓN DE)": "30",
    "NAVARRA (COMUNIDAD FORAL DE)": "31",
    "RIOJA (LA)": "26",
}

#: Historical names, 40-char truncations, and spelling variants in MIVAU's tables -> INE 5-digit code.
MANUAL_ALIASES: dict[tuple[str, str], str] = {
    ("01", "Arrazua-Ubarrundia"): "01008",
    ("01", "Legutiano"): "01058",
    ("03", "Adsubia"): "03001",
    ("03", "Alcocer de Planes"): "03007",
    ("03", "Facheca"): "03067",
    ("05", "Manjabálago"): "05119",
    ("06", "Guadiana del Caudillo"): "06903",
    ("07", "Deyá"): "07018",
    ("07", "Palma de Mallorca"): "07040",
    ("07", "Santa Eulalia del Río"): "07054",
    ("08", "Bigues i Riells"): "08023",
    ("08", "Santa Maria de Corcó"): "08254",
    ("09", "Castrillo Matajudíos"): "09090",
    ("09", "Santa María Rivarredonda"): "09353",
    ("09", "Villarcayo de Merindad de Castilla la Vi"): "09903",
    ("10", "Aldehuela de Jerte"): "10016",
    ("10", "Collado"): "10065",
    ("10", "Higuera"): "10097",
    ("12", "Benasal"): "12026",
    ("12", "Benlloch"): "12029",
    ("12", "Herbés"): "12068",
    ("12", "Sarratella"): "12103",
    ("12", "Vistabella del Maestrazgo"): "12139",
    ("15", "Oza-Cesuras * Unión de municipios Oza y Cesuras"): "15902",
    ("16", "Arcas del Villar"): "16905",
    ("16", "Pozorrubio"): "16167",
    ("16", "Puebla de Don Francisco"): "16173",
    ("17", "Brunyola"): "17028",
    ("17", "Calonge"): "17034",
    ("17", "Castell-Platja d'Aro"): "17048",
    ("17", "Cruïlles, Monells i Sant Sadurní de l'He"): "17901",
    ("17", "Masarac"): "17100",
    ("18", "Otura"): "18149",
    ("18", "Pinar (El)"): "18910",
    ("20", "Bidegoian"): "20024",
    ("22", "Torla"): "22230",
    ("22", "Veracruz"): "22246",
    ("23", "Torre del Campo"): "23086",
    ("24", "Candín"): "24036",
    ("24", "Villadecanes"): "24206",
    ("26", "Lumbreras"): "26091",
    ("27", "Alfoz"): "27002",
    ("28", "Gargantilla del Lozoya y Pinilla de Buit"): "28063",
    ("31", "Atez"): "31040",
    ("31", "Egüés"): "31086",
    ("31", "Goñi"): "31118",
    ("31", "Noáin (Valle de Elorz)/Noain (Elortzibar)"): "31088",
    ("31", "Noáin (Valle de Elorz)/Noain (Elortzibar"): "31088",
    ("31", "Oitz"): "31187",
    ("31", "Ollo"): "31194",
    ("31", "Orbaitzeta"): "31195",
    ("31", "Urrotz"): "31244",
    ("32", "Castro Caldelas"): "32023",
    ("36", "Cangas"): "36008",
    ("38", "Vilaflor"): "38052",
    ("40", "Pradales"): "40161",
    ("40", "San Ildefonso"): "40181",
    ("43", "Bisbal de Falset (La)"): "43027",
    ("43", "Roda de Barà"): "43131",
    ("43", "Sant Carles de la Ràpita"): "43136",
    ("45", "Iglesuela (La)"): "45079",
    ("46", "Alfara de Algimia"): "46024",
    ("46", "Alfarp"): "46026",
    ("46", "Algimia de Alfara"): "46030",
    ("46", "Benisanó"): "46067",
    ("46", "Benisuera"): "46069",
    ("46", "Guadasequies"): "46138",
    ("46", "Masalavés"): "46162",
    ("46", "Puig"): "46204",
    ("46", "Sant Joan de l'Ènova"): "46222",
    ("46", "Villanueva de Castellón"): "46257",
    ("48", "Arrankudiaga"): "48009",
    ("48", "Sopelana"): "48085",
    ("49", "Corrales"): "49054",
    ("50", "Jarque"): "50130",
}

ARTICLE_RE = r"(?:el|la|los|las|l'|les|els|a|as|o|os|es|sa|ses)"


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


def build_reference_lookups() -> tuple[dict[str, str], dict[str, dict[str, set[str]]], dict[str, dict[str, set[str]]], dict[str, dict[str, set[str]]]]:
    provs = pd.read_parquet(DATA_DIR / "processed/provinces/provinces.parquet", columns=["ine_code", "name"])
    muns = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code", "name"])

    prov_lookup: dict[str, str] = {}
    for code, name in zip(provs["ine_code"], provs["name"]):
        for part in (name, *name.split("/")):
            prov_lookup[norm_ascii(part)] = code
            prov_lookup[strip_articles(part)] = code
    prov_lookup["vizcaya"] = "48"
    prov_lookup["guipuzcoa"] = "20"
    prov_lookup["alava"] = "01"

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


def resolve_province(label: str, prov_lookup: dict[str, str]) -> str | None:
    if label in UNIPROVINCIAL_HEADERS:
        return UNIPROVINCIAL_HEADERS[label]
    for part in (label, *label.split("/")):
        found = prov_lookup.get(norm_ascii(part)) or prov_lookup.get(strip_articles(part))
        if found:
            return found
    return None


def resolve_municipality(
    prov: str,
    label: str,
    mun_exact: dict[str, dict[str, set[str]]],
    mun_norm: dict[str, dict[str, set[str]]],
    mun_stripped: dict[str, dict[str, set[str]]],
) -> str:
    if (prov, label) in MANUAL_ALIASES:
        return MANUAL_ALIASES[(prov, label)]
    for stage, fn in (
        (mun_exact, lambda s: s.strip().lower()),
        (mun_norm, norm_ascii),
        (mun_stripped, strip_articles),
    ):
        table = stage[prov]
        candidates: set[str] = set()
        for part in (label, *label.split("/")):
            candidates |= table.get(fn(part), set())
        if len(candidates) == 1:
            return next(iter(candidates))
    raise ValueError(f"Could not uniquely match municipality ({prov}, {label!r})")


def parse_periods(rows: list[list]) -> list[tuple[int, int]]:
    """Extracts (col_idx, YYYYMM) pairs from MIVAU's multi-row year/quarter header."""
    year_row = rows[5]
    quarter_row = rows[7]
    periods: list[tuple[int, int]] = []
    current_year: int | None = None
    for col_idx in range(2, len(quarter_row)):
        y_text = str(year_row[col_idx]).strip() if col_idx < len(year_row) else ""
        if y_text:
            match = re.search(r"(\d{4})", y_text)
            if not match:
                raise ValueError(f"Unexpected year header cell {y_text!r} at column {col_idx}")
            current_year = int(match.group(1))
        q_text = str(quarter_row[col_idx]).strip()
        if not q_text:
            continue
        q_match = re.match(r"^([1-4])", q_text)
        if not q_match or current_year is None:
            raise ValueError(f"Unexpected quarter header {q_text!r} at column {col_idx}")
        quarter = int(q_match.group(1))
        periods.append((col_idx, current_year * 100 + quarter * 3))
    return periods


def map_base_rows(rows: list[list]) -> dict[int, str]:
    """Maps data row indices of the total table (34010210) to unique 5-digit INE municipality codes."""
    prov_lookup, mun_exact, mun_norm, mun_stripped = build_reference_lookups()
    cur_prov: str | None = None
    row_to_code: dict[int, str] = {}
    seen: dict[str, int] = {}

    for row_idx in range(8, len(rows)):
        row = rows[row_idx]
        label = str(row[0]).strip() if row else ""
        if not label or label.startswith("*"):
            continue
        has_data = any(str(cell).strip() != "" for cell in row[2:])
        if not has_data:
            if label in CCAA_HEADERS:
                cur_prov = None
                continue
            pcode = resolve_province(label, prov_lookup)
            if pcode:
                cur_prov = pcode
                continue
            raise ValueError(f"Row {row_idx}: unrecognized header row {label!r}")

        if label == "CEUTA":
            code = "51001"
        elif label == "MELILLA":
            code = "52001"
        else:
            if cur_prov is None:
                raise ValueError(f"Row {row_idx}: municipality {label!r} appeared before any province header")
            code = resolve_municipality(cur_prov, label, mun_exact, mun_norm, mun_stripped)

        if code in seen:
            raise ValueError(f"Duplicate municipality code {code} at rows {seen[code]} and {row_idx} ({label!r})")
        seen[code] = row_idx
        row_to_code[row_idx] = code

    log.info("Mapped %d municipality rows to unique 5-digit INE codes", len(row_to_code))
    return row_to_code


def extract_table(
    rows: list[list],
    tx_type: str,
    row_to_code: dict[int, str],
    base_labels: dict[int, str],
    periods: list[tuple[int, int]],
) -> pd.DataFrame:
    """Extracts (code, period, transaction_type, value) from one MIVAU spreadsheet."""
    if parse_periods(rows) != periods:
        raise ValueError(f"{tx_type}: period columns differ from total table")

    # Verify row alignment against total table (allowing MIVAU's known blank cell on Montecorto in 34010240,
    # missing closing paren on Noáin, and article-case variants).
    for row_idx, base_label in base_labels.items():
        cur_label = str(rows[row_idx][0]).strip()
        if not cur_label:
            if tx_type == "new" and base_label == "Montecorto":
                continue
            raise ValueError(f"{tx_type}: unexpected blank label at row {row_idx} (expected {base_label!r})")
        if norm_ascii(cur_label).rstrip(")") != norm_ascii(base_label).rstrip(")"):
            raise ValueError(f"{tx_type}: row {row_idx} misaligned ({cur_label!r} vs {base_label!r})")

    row_indices = sorted(row_to_code)
    codes_arr = np.array([row_to_code[i] for i in row_indices], dtype=object)
    n_rows = len(row_indices)
    chunks: list[pd.DataFrame] = []
    for col_idx, period in periods:
        vals = np.fromiter(
            (
                float(rows[i][col_idx])
                if col_idx < len(rows[i])
                and isinstance(rows[i][col_idx], (int, float))
                and not (isinstance(rows[i][col_idx], float) and np.isnan(rows[i][col_idx]))
                else np.nan
                for i in row_indices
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
                    "period": np.int32(period),
                    "transaction_type": tx_type,
                    "value": vals[mask],
                }
            )
        )
    frame = pd.concat(chunks, ignore_index=True)
    log.info("Parsed %s: %d rows", tx_type, len(frame))
    return frame


def internal_consistency_checks(municipality_frame: pd.DataFrame) -> list[dict]:
    """Checks total == free + protected and total == new + second_hand at municipality level."""
    wide = municipality_frame.pivot(index=["code", "period"], columns="transaction_type", values="value")
    total = wide["total"].dropna()
    checks = []
    for name, a, b in (("free_plus_protected", "free", "protected"), ("new_plus_second_hand", "new", "second_hand")):
        summed = wide[a].fillna(0.0) + wide[b].fillna(0.0)
        diff = (total - summed.loc[total.index]).abs()
        checks.append(
            {
                "level": f"municipality_{name}",
                "compared": int(len(total)),
                "mismatches": int((diff > 1e-6).sum()),
                "max_difference": float(diff.max()) if len(diff) else 0.0,
            }
        )
    return checks


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw = raw_dir(PIPELINE, retrieved)
    paths = {}
    for tx_type, table_id in TABLES.items():
        target = raw / f"mivau_{table_id}.xls"
        if refresh or not target.exists():
            download(BASE_URL.format(table=table_id), target)
        else:
            log.info("Using today's download %s", target)
        paths[tx_type] = target

    sheets = {}
    for tx_type, path in paths.items():
        wb = CalamineWorkbook.from_path(str(path))
        sheets[tx_type] = wb.get_sheet_by_name(wb.sheet_names[0]).to_python()

    total_rows = sheets["total"]
    periods = parse_periods(total_rows)
    row_to_code = map_base_rows(total_rows)
    base_labels = {idx: str(total_rows[idx][0]).strip() for idx in row_to_code}

    parts = [
        extract_table(sheets[tx_type], tx_type, row_to_code, base_labels, periods)
        for tx_type in TABLES
    ]
    base = pd.concat(parts, ignore_index=True)

    checks = internal_consistency_checks(base)
    log.info("Internal consistency checks (MIVAU source files): %s", checks)

    frames = rollup(base, "municipality", ["transaction_type"])
    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)

    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "page": SOURCE_PAGE,
            "url": BASE_URL,
            "tables": list(TABLES.values()),
            "note": (
                "MIVAU Boletín Estadístico (notary housing transactions). "
                "Periods encoded as quarter-end YYYYMM (Q1=03, Q2=06, Q3=09, Q4=12). "
                "8,131 municipalities mapped (Usansolo, created late 2023, not yet separated by MIVAU); "
                "province, autonomous_community and country rolled up by sum."
            ),
        },
        "raw": {p.name: sha256(p) for p in paths.values()},
        "periods": [p for _, p in periods],
        "rows_by_level": rows,
        "entities_by_level": {level: int(f["entity_id"].nunique()) for level, f in frames.items()},
        "checks": checks,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Quarterly housing transactions (MIVAU), municipalities rolled up to Spain.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
