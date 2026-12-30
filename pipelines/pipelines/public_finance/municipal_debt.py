"""
Municipal outstanding debt (Deuda viva de los Ayuntamientos) from the Ministry of Finance
(Ministerio de Hacienda, Central de Información Económico-Financiera / CDI), 2008–2025.

Each annual Excel workbook reports debt as of 31 December in thousands of euros (miles de euros)
for every Spanish municipality (ayuntamiento). This pipeline downloads all editions, normalizes
amounts to euros (€), validates 5-digit INE municipality codes against the current gazetteer
(preserving pre-merger codes for the years they existed so they align with official population
figures), and rolls totals up to province, autonomous community and Spain.

    python pipelines/public_finance/municipal_debt.py [--refresh]
"""

import argparse
import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from common.download import download, sha256
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import rollup, write_levels

log = logging.getLogger(__name__)

PIPELINE = "public_finance"
DATASET = "municipal_debt"
SOURCE_PAGE = "https://www.hacienda.gob.es/es-ES/CDI/Paginas/SistemasFinanciacionDeuda/InformacionEELLs/DeudaViva.aspx"

#: Annual municipal debt workbooks published on Hacienda's Deuda Viva page (2008–2025).
DEBT_URLS: dict[int, str] = {
    2008: "https://www.hacienda.gob.es/sgfal/oficina%20virtual%20entidades%20locales/deuda_aytos_2008_con_poblacion.xls",
    2009: "https://www.hacienda.gob.es/sgfal/oficina%20virtual%20entidades%20locales/deuda_aytos_2009.xls",
    2010: "https://www.hacienda.gob.es/sgfal/dgcfel/deudaviva/deudavivaayuntamientos2010.xls",
    2011: "https://www.hacienda.gob.es/sgfal/dgcfel/deudaviva/deudavivaayuntamientos2011.xls",
    2012: "https://www.hacienda.gob.es/sgfal/dgcfel/deudaviva/deudavivaayuntamientos2012.xls",
    2013: "https://www.hacienda.gob.es/sgfal/dgcfel/deudaviva/deuda%20viva%20ayuntamientos%202013_v20140709.xls",
    2014: "https://www.hacienda.gob.es/sgfal/dgcfel/deudaviva/deuda%20viva%20ayuntamientos%202014__ovel_20150630.xls",
    2015: "https://www.hacienda.gob.es/sgfal/dgcfel/deudaviva/deuda%20viva%20ayuntamientos%202015__ovel_20160506.xls",
    2016: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2016/deuda_viva_ayuntamientos_2016__ovel_20170630.xlsx",
    2017: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2017/deuda%20viva%20ayuntamientos%20201712.xls",
    2018: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2018/deuda_viva_ayuntamientos_20181231.xls",
    2019: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2019/deuda_viva_ayuntamientos_20191231.xls",
    2020: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2020/deuda-viva-ayuntamientos-20201231.xls",
    2021: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2021/deuda-viva-ayuntamientos-20211231.xlsx",
    2022: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2022/deuda-viva-ayuntamientos-202212.xlsx",
    2023: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2023/deuda-viva-ayuntamientos-202312.xlsx",
    2024: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2024/deuda-viva-ayuntamientos-202412.xlsx",
    2025: "https://www.hacienda.gob.es/cdi/sist%20financiacion%20y%20deuda/informacioneells/2025/deuda-viva-ayuntamientos-202512.xlsx",
}

#: Pre-merger municipalities that existed in older editions (kept as published so they match official population).
HISTORIC_MUNICIPALITIES = {
    "15026": "Cesuras (merged into 15902 Oza-Cesuras in 2013)",
    "15063": "Oza dos Ríos (merged into 15902 Oza-Cesuras in 2013)",
    "36011": "Cerdedo (merged into 36902 Cerdedo-Cotobade in 2016)",
    "36012": "Cotobade (merged into 36902 Cerdedo-Cotobade in 2016)",
}


def fetch(year: int, url: str, folder: Path, refresh: bool) -> Path:
    ext = ".xlsx" if url.lower().endswith(".xlsx") else ".xls"
    target = folder / f"deuda_ayuntamientos_{year}{ext}"
    if refresh or not target.exists() or target.stat().st_size == 0:
        download(url, target)
    return target


def _find_header_row(df: pd.DataFrame, year: int) -> int:
    for idx in range(min(30, len(df))):
        row_text = " ".join(str(x) for x in df.iloc[idx].tolist() if pd.notna(x)).lower()
        if "provin" in row_text and "municipio" in row_text:
            return idx
    raise ValueError(f"{year}: could not locate header row in municipal debt workbook")


def _find_column(headers: list[str], predicate, label: str, year: int) -> int:
    matches = [i for i, h in enumerate(headers) if predicate(h.lower())]
    if not matches:
        raise ValueError(f"{year}: could not find {label} column in headers {headers!r}")
    return matches[0]


def parse_year(year: int, path: Path, current_muns: set[str]) -> tuple[pd.DataFrame, dict]:
    xl = pd.ExcelFile(path, engine="calamine")
    sheet = "Datos" if "Datos" in xl.sheet_names else xl.sheet_names[0]
    raw = pd.read_excel(xl, sheet_name=sheet, header=None)

    hdr_idx = _find_header_row(raw, year)
    headers = [" ".join(str(x).split()) if pd.notna(x) else "" for x in raw.iloc[hdr_idx].tolist()]

    prov_col = _find_column(headers, lambda h: ("código" in h or "codigo" in h) and "provin" in h, "province code", year)
    mun_col = _find_column(headers, lambda h: ("código" in h or "codigo" in h) and "municipio" in h, "municipality code", year)
    debt_col = _find_column(headers, lambda h: "deuda" in h, "debt", year)

    debt_header = headers[debt_col]
    if "miles" not in debt_header.lower():
        raise ValueError(f"{year}: expected debt in thousands of euros ('miles'), got header {debt_header!r}")

    data = raw.iloc[hdr_idx + 1 :].copy()
    # Editions 2016–2021 include a second technical-name header row (cdcdad, cdprov, cdcorp, ImpDeudViva).
    if not data.empty:
        first_row = " ".join(str(x) for x in data.iloc[0].tolist() if pd.notna(x)).lower()
        if "cdprov" in first_row or "cdcorp" in first_row:
            data = data.iloc[1:]

    prov = data[prov_col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    mun = data[mun_col].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    valid = prov.str.fullmatch(r"\d{1,2}") & mun.str.fullmatch(r"\d{1,3}")

    frame = pd.DataFrame(
        {
            "code": prov[valid].str.zfill(2) + mun[valid].str.zfill(3),
            "period": year,
            "public_finance_metric": "debt",
            # Convert thousands of euros to euros.
            "value": (pd.to_numeric(data.loc[valid, debt_col], errors="coerce") * 1_000.0).round(2),
        }
    )

    if frame["value"].isna().any():
        raise ValueError(f"{year}: {int(frame['value'].isna().sum())} non-numeric debt cells")
    if (frame["value"] < 0).any():
        raise ValueError(f"{year}: negative debt values found")
    if frame["code"].duplicated().any():
        dups = frame.loc[frame["code"].duplicated(), "code"].tolist()
        raise ValueError(f"{year}: duplicate municipality codes: {dups[:10]}")

    unknown = sorted(set(frame["code"]) - current_muns)
    unexpected = sorted(set(unknown) - set(HISTORIC_MUNICIPALITIES))
    if unexpected:
        raise ValueError(f"{year}: unexpected municipality codes not in current gazetteer: {unexpected}")

    info = {
        "file": path.name,
        "url": DEBT_URLS[year],
        "sha256": sha256(path),
        "bytes": path.stat().st_size,
        "debt_header": debt_header,
        "municipalities": int(len(frame)),
        "historic_codes": unknown,
        "total_eur": round(float(frame["value"].sum()), 2),
    }
    log.info("%d: %d municipalities, total %.2f M€ (historic: %s)", year, len(frame), info["total_eur"] / 1e6, unknown or "none")
    return frame, info


def run(refresh: bool) -> None:
    retrieved = date.today().isoformat()
    raw = raw_dir(PIPELINE, retrieved)
    current_muns = set(pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code"])["ine_code"])

    parts: list[pd.DataFrame] = []
    files_meta: dict[str, dict] = {}
    for year, url in sorted(DEBT_URLS.items()):
        path = fetch(year, url, raw, refresh)
        frame, info = parse_year(year, path, current_muns)
        parts.append(frame)
        files_meta[str(year)] = info

    base = pd.concat(parts, ignore_index=True)
    frames = rollup(base, "municipality", ["public_finance_metric"])

    out = output_dir(PIPELINE) / DATASET
    rows = write_levels(frames, out)

    metadata = {
        "dataset": DATASET,
        "retrieved_at": retrieved,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "url": SOURCE_PAGE,
            "publisher": "Ministerio de Hacienda (CDI)",
            "units_converted": "miles de euros -> euros (× 1,000)",
            "files": files_meta,
        },
        "periods": [min(DEBT_URLS), max(DEBT_URLS)],
        "rows_by_level": rows,
        "historic_municipalities": HISTORIC_MUNICIPALITIES,
    }
    (out / "meta.json").write_text(json.dumps(metadata, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s: %s", out, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Municipal outstanding debt (Ayuntamientos), 2008–2025, from the Ministry of Finance.")
    parser.add_argument("--refresh", action="store_true", help="download again even if today's copy exists")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
