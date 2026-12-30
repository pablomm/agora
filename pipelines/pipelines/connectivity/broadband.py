"""
Fixed broadband and mobile network coverage in Spain (2021–2025) published by SETELECO
(Secretaría de Estado de Telecomunicaciones e Infraestructuras Digitales, Ministerio para la
Transformación Digital y de la Función Pública).

Uses the georeferenced cadastral-parcel dwelling coverage series (`%viviendas`, 2021–2025, reference
date June each year). All four territorial levels — municipality, province, autonomous community and
Spain — are kept directly as published in the workbook (`origin = published`), expressed as
percentages in [0, 100].

    python pipelines/connectivity/broadband.py [--refresh]
"""

import argparse
import json
import logging
import re
from datetime import date, datetime, timezone

import pandas as pd

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import ccaa_by_province, entity_ids, write_levels

log = logging.getLogger(__name__)

PIPELINE = "connectivity"
DATASET = "broadband_coverage"
SOURCE_URL = (
    "https://digital.gob.es/content/dam/portal-mtdfp/avance-digital/"
    "telecomunicacion-e-infraestructuras-digitales/areas_interes/banda-ancha/"
    "cobertura/documents/Cobertura_BA_Espa%C3%B1a_2021-2025_MUN_PROV_CCAA_Nacional_datosgob_DEF.xlsx"
)
RAW_FILENAME = "Cobertura_BA_Espana_2021-2025.xlsx"

SHEETS = {
    "municipality": "Municipio_%viviendas",
    "province": "Provincia_%viviendas",
    "autonomous_community": "CCAA_%viviendas",
    "country": "Nacional_%viviendas",
}

#: Ordered regex rules mapping SETELECO column prefixes to `connectivity_tech` dimension codes.
TECH_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^Inal[áa]mbrico fijo\s*\(junio\s+(\d{4})\)$", re.IGNORECASE), "fixed_wireless"),
    (re.compile(r"^FTTH\s*\(junio\s+(\d{4})\)$", re.IGNORECASE), "ftth"),
    (re.compile(r"^HFC\s*\(junio\s+(\d{4})\)$", re.IGNORECASE), "hfc"),
    (re.compile(r"^Cob\.\s*30Mbps.*\(junio\s+(\d{4})\)$", re.IGNORECASE), "speed_30mbps"),
    (re.compile(r"^Cob\.\s*100Mbps.*\(junio\s+(\d{4})\)$", re.IGNORECASE), "speed_100mbps"),
    (re.compile(r"^Cob\.\s*1Gbps.*\(junio\s+(\d{4})\)$", re.IGNORECASE), "speed_1gbps"),
    (re.compile(r"^4G\s*\(junio\s+(\d{4})\)$", re.IGNORECASE), "mobile_4g"),
    (re.compile(r"^5G-Banda\s*3,5GHz\s*\(junio\s+(\d{4})\)$", re.IGNORECASE), "mobile_5g_3500"),
    (re.compile(r"^5G\s*\(junio\s+(\d{4})\)$", re.IGNORECASE), "mobile_5g"),
]


def _clean_header(col: str) -> str:
    return re.sub(r"\s+", " ", str(col)).strip()


def _parse_data_columns(columns: list[str]) -> list[tuple[str, str, int]]:
    """Returns (original_col_name, tech_code, year) for every coverage column in a sheet."""
    matched: list[tuple[str, str, int]] = []
    unmatched: list[str] = []
    for col in columns:
        cleaned = _clean_header(col)
        if "junio" not in cleaned.lower():
            continue
        hit = None
        for pattern, tech in TECH_PATTERNS:
            m = pattern.match(cleaned)
            if m:
                hit = (col, tech, int(m.group(1)))
                break
        if hit is None:
            unmatched.append(cleaned)
        else:
            matched.append(hit)
    if unmatched:
        raise ValueError(f"Unrecognized coverage columns: {unmatched}")
    if not matched:
        raise ValueError("No coverage columns matched in sheet")
    return matched


def _melt_sheet(df: pd.DataFrame, codes: pd.Series, level: str) -> pd.DataFrame:
    col_specs = _parse_data_columns(list(df.columns))
    if codes.duplicated().any():
        raise ValueError(f"{level}: duplicate territory codes")

    pieces = []
    for col, tech, year in col_specs:
        vals = pd.to_numeric(df[col], errors="raise")
        if vals.isna().any():
            raise ValueError(f"{level} {tech} {year}: unexpected null values")
        if (vals < 0).any() or (vals > 1.0001).any():
            raise ValueError(f"{level} {tech} {year}: values outside [0, 1]: [{vals.min()}, {vals.max()}]")
        pct = (vals * 100.0).clip(0.0, 100.0).round(4)
        pieces.append(
            pd.DataFrame(
                {
                    "code": codes.values,
                    "period": year,
                    "connectivity_tech": tech,
                    "value": pct.values,
                }
            )
        )
    frame = pd.concat(pieces, ignore_index=True)
    frame.insert(0, "entity_id", entity_ids(frame["code"], level))
    frame["origin"] = "published"
    return frame.sort_values(["entity_id", "period", "connectivity_tech"], ignore_index=True)


def parse_workbook(path) -> tuple[dict[str, pd.DataFrame], dict]:
    muns_ref = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code"])
    provs_ref = pd.read_parquet(DATA_DIR / "processed/provinces/provinces.parquet", columns=["ine_code"])
    ccaas_ref = pd.read_parquet(
        DATA_DIR / "processed/autonomous_communities/autonomous_communities.parquet", columns=["ine_code"]
    )
    ccaa_map = ccaa_by_province()

    # 1. Municipality sheet — also provides exact name -> INE code lookups for Province and CCAA.
    df_mun = pd.read_excel(path, sheet_name=SHEETS["municipality"], engine="calamine")
    mun_codes = df_mun["CMUN"].astype(str).str.strip().str.zfill(5)
    expected_muns = set(muns_ref["ine_code"])
    if set(mun_codes) != expected_muns:
        missing = sorted(expected_muns - set(mun_codes))
        extra = sorted(set(mun_codes) - expected_muns)
        raise ValueError(f"Municipality code mismatch: missing={missing[:10]}, extra={extra[:10]}")

    prov_lookup_df = pd.DataFrame(
        {"prov_name": df_mun["Provincia"].astype(str).str.strip(), "prov_code": mun_codes.str[:2]}
    ).drop_duplicates()
    if len(prov_lookup_df) != 52 or prov_lookup_df["prov_name"].duplicated().any():
        raise ValueError("Ambiguous province name -> code mapping in Municipality sheet")
    prov_name_to_code = dict(zip(prov_lookup_df["prov_name"], prov_lookup_df["prov_code"]))

    ccaa_lookup_df = pd.DataFrame(
        {
            "ccaa_name": df_mun["Comunidad Autónoma"].astype(str).str.strip(),
            "ccaa_code": mun_codes.str[:2].map(ccaa_map),
        }
    ).drop_duplicates()
    if len(ccaa_lookup_df) != 19 or ccaa_lookup_df["ccaa_name"].duplicated().any():
        raise ValueError("Ambiguous CCAA name -> code mapping in Municipality sheet")
    ccaa_name_to_code = dict(zip(ccaa_lookup_df["ccaa_name"], ccaa_lookup_df["ccaa_code"]))
    # Handle case/accent normalization between Municipio sheet (title case) and CCAA sheet (UPPERCASE).
    ccaa_norm_to_code = {k.upper().replace("Í", "I"): v for k, v in ccaa_name_to_code.items()}

    frames: dict[str, pd.DataFrame] = {}
    frames["municipality"] = _melt_sheet(df_mun, mun_codes, "municipality")

    # 2. Province sheet
    df_prov = pd.read_excel(path, sheet_name=SHEETS["province"], engine="calamine")
    prov_codes = df_prov["Provincia"].astype(str).str.strip().map(prov_name_to_code)
    if prov_codes.isna().any() or set(prov_codes) != set(provs_ref["ine_code"]):
        unmapped = df_prov.loc[prov_codes.isna(), "Provincia"].tolist()
        raise ValueError(f"Province code mismatch: unmapped={unmapped}")
    frames["province"] = _melt_sheet(df_prov, prov_codes, "province")

    # 3. Autonomous community sheet
    df_ccaa = pd.read_excel(path, sheet_name=SHEETS["autonomous_community"], engine="calamine")
    raw_ccaa_names = df_ccaa["Comunidad Autónoma"].astype(str).str.strip()
    ccaa_codes = raw_ccaa_names.map(
        lambda name: ccaa_name_to_code.get(name) or ccaa_norm_to_code.get(name.upper().replace("Í", "I"))
    )
    if ccaa_codes.isna().any():
        # Match by normalized tokens if parenthetical form differs (e.g. "MADRID (COMUNIDAD DE)" vs "Comunidad de Madrid")
        def _tokens(s: str) -> set[str]:
            cleaned = re.sub(r"[^A-Z0-9]+", " ", s.upper().translate(str.maketrans("ÁÉÍÓÚÜ", "AEIOUU"))).strip()
            return {w for w in cleaned.split() if w not in {"DE", "DEL", "LA", "LAS", "EL", "LOS", "Y"}}

        ref_tokens = [(code, _tokens(name)) for name, code in ccaa_name_to_code.items()]
        resolved = []
        for name, existing in zip(raw_ccaa_names, ccaa_codes):
            if pd.notna(existing):
                resolved.append(existing)
                continue
            toks = _tokens(name)
            matches = [code for code, rtoks in ref_tokens if toks == rtoks or toks <= rtoks or rtoks <= toks]
            if len(matches) != 1:
                raise ValueError(f"Could not uniquely map CCAA {name!r} (candidates={matches})")
            resolved.append(matches[0])
        ccaa_codes = pd.Series(resolved, index=df_ccaa.index)
    if set(ccaa_codes) != set(ccaas_ref["ine_code"]):
        raise ValueError(f"CCAA code set mismatch: got {sorted(set(ccaa_codes))}")
    frames["autonomous_community"] = _melt_sheet(df_ccaa, ccaa_codes, "autonomous_community")

    # 4. National sheet
    df_nat = pd.read_excel(path, sheet_name=SHEETS["country"], engine="calamine")
    if len(df_nat) != 1:
        raise ValueError(f"Expected 1 national row, got {len(df_nat)}")
    frames["country"] = _melt_sheet(df_nat, pd.Series(["es"], index=df_nat.index), "country")

    nat = frames["country"]
    latest = int(nat["period"].max())
    latest_nat = (
        nat[nat["period"] == latest].set_index("connectivity_tech")["value"].round(2).to_dict()
    )
    periods = sorted(int(p) for p in nat["period"].unique())
    techs_by_period = {
        str(p): sorted(nat.loc[nat["period"] == p, "connectivity_tech"].unique().tolist())
        for p in periods
    }
    summary = {
        "periods": periods,
        "technologies_by_period": techs_by_period,
        f"spain_{latest}_pct": latest_nat,
    }
    return frames, summary


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw_folder = raw_dir(PIPELINE, retrieved)
    raw_path = raw_folder / RAW_FILENAME
    if refresh or not raw_path.exists():
        download(SOURCE_URL, raw_path)

    frames, summary = parse_workbook(raw_path)
    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)

    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "kind": "seteleco_excel",
            "url": SOURCE_URL,
            "sheets": SHEETS,
        },
        "raw": {
            "path": str(raw_path),
            "bytes": raw_path.stat().st_size,
            "sha256": sha256(raw_path),
        },
        "periods": summary["periods"],
        "rows_by_level": rows,
        "summary": summary,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s: %s (Spain latest: %s)", out, rows, summary[f"spain_{max(summary['periods'])}_pct"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SETELECO fixed broadband and mobile coverage (2021-2025).")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
