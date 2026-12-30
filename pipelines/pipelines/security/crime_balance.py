"""
Annual Criminality Balance (Ministerio del Interior — Secretaría de Estado de Seguridad, Balance
Trimestral de Criminalidad, Q4 full-year enero–diciembre) from 2016 to 2025, at municipality,
province, autonomous community and country level.

Because quarterly balances are year-to-date cumulative (Q1 = 3 months, Q2 = 6 months, Q3 = 9
months, Q4 = 12 months), only full-year Q4 balances (`enero–diciembre`) are ingested as yearly
periods (`YYYY`) so annual counts and rates per 1,000 residents are strictly comparable across
years.

Each Q4 balance publishes the reference year and the revised prior year (and the 2022 Q4 balance
additionally publishes 2019 and 2021 under the 19-indicator scheme including cybercrime). For every
year 2016–2025, the pipeline selects the most recent Q4 edition that publishes that full year,
giving consolidated/revised figures and consistent modern indicators:
- 2016–2025: total criminal offences and 13 specific conventional offence categories (homicide,
  attempted homicide, assault/injury, kidnapping, sexual offences, rape, violent robbery, burglary,
  residential burglary, theft, vehicle theft, drug trafficking).
- 2019 and 2021–2025: full 19-indicator breakdown including conventional crime subtotal, other
  conventional crime, cybercrime subtotal, cyber fraud and other cybercrime.

Municipal coverage follows SES publication thresholds: municipalities >30,000 inhabitants in
2016–2020 and >20,000 inhabitants from 2021 onwards (427 municipalities in 2025, >70% of Spain's
population). Provinces, autonomous communities and Spain are ingested directly from their official
SES tables (`origin = "published"`).

    python pipelines/security/crime_balance.py [--refresh]
"""

import argparse
import json
import logging
import re
import unicodedata
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import pandas as pd
import requests
import urllib3

from common.download import sha256
from common.ine import values as parse_ine_values
from common.paths import DATA_DIR, output_dir, raw_dir
from common.rollup import COUNTRY_ID, entity_ids, write_levels

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger(__name__)

PIPELINE = "security"
DATASET = "crime_balance"
PORTAL_URL = "https://estadisticasdecriminalidad.ses.mir.es/publico/portalestadistico/balances.html"
JAXI_INDEX_URL = "https://estadisticasdecriminalidad.ses.mir.es/sec/dynPx/inebase/index.htm"
JAXI_CSV_URL = "https://estadisticasdecriminalidad.ses.mir.es/sec/jaxiPx/files/_px/es/csv_bdsc/DatosBalanceAnt/l0/{file_id}.csv"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AgoraPipelines/1.0)"}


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


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _article_variants(name: str) -> list[str]:
    out = {_norm(name)}
    m = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", name.strip())
    if m:
        out.add(_norm(f"{m.group(2)} {m.group(1)}"))
        out.add(_norm(m.group(1)))
    m2 = re.match(r"^(.*?),\s*(el|la|los|las|l'|es|sa|ses|o|a|os|as|lo|els|les)\s*$", name.strip(), re.I)
    if m2:
        out.add(_norm(f"{m2.group(2)} {m2.group(1)}"))
        out.add(_norm(m2.group(1)))
    if "/" in name:
        for part in name.split("/"):
            if part.strip():
                out.add(_norm(part))
                for v in _article_variants(part):
                    out.add(v)
    return [v for v in out if v]


def map_crime_type(label: str) -> str | None:
    """Maps SES 'Tipología penal' strings across 2017-2025 Q4 editions to Agora crime_type codes."""
    n = _norm(label)
    if "total infracciones penales" in n:
        return "total"
    if "criminalidad convencional" in n and "resto" not in n:
        return "conventional"
    if "cibercriminalidad" in n:
        return "cybercrime"
    if "homicidios dolosos y asesinatos consumados" in n:
        return "homicide"
    if "homicidios dolosos y asesinatos en grado tentativa" in n:
        return "attempted_homicide"
    if "lesiones y rina tumultuaria" in n:
        return "assault_injury"
    if re.search(r"\bsecuestro\b", n):
        return "kidnapping"
    if "agresion sexual con penetracion" in n:
        return "sexual_assault_penetration"
    if "resto de delitos contra la libertad" in n:
        return "other_sexual_offenses"
    if "delitos contra la libertad" in n:
        return "sexual_offenses"
    if "robos con violencia e intimidacion" in n or "robo con violencia e intimidacion" in n:
        return "violent_robbery"
    if "robos con fuerza en domicilios establecimientos" in n:
        return "burglary"
    if "robos con fuerza en domicilios" in n:
        return "burglary_dwellings"
    if re.search(r"\bhurtos\b", n):
        return "theft"
    if "sustracciones de vehiculos" in n or "sustraccion vehiculos" in n:
        return "vehicle_theft"
    if "trafico de drogas" in n:
        return "drug_trafficking"
    if "resto de criminalidad convencional" in n:
        return "other_conventional"
    if "estafas informaticas" in n:
        return "cyber_fraud"
    if "otros ciberdelitos" in n:
        return "other_cybercrime"
    # Pre-2021 'Resto de infracciones penales' combined conventional remainder + cybercrime: skip to
    # avoid a silent break in series with 'other_conventional'.
    return None


def discover_q4_editions() -> list[tuple[int, dict[str, str]]]:
    """
    Scrapes the SES balances portal for all Q4 paths (`/DatosBalanceAnt/{YYYY}4/`) from 20174
    onwards (20174 also publishes 2016 in the modern 14-indicator taxonomy) and discovers the three
    jaxiPx CSV file IDs (`ccaa`, `province`, `municipality`) for each edition.
    """
    r = requests.get(PORTAL_URL, headers=HEADERS, timeout=30, verify=False)
    r.raise_for_status()
    q4_years = sorted({int(y) for y in re.findall(r"/DatosBalanceAnt/(\d{4})4/", r.text) if int(y) >= 2017})
    if not q4_years:
        raise RuntimeError(f"No Q4 balance editions found at {PORTAL_URL}")

    editions: list[tuple[int, dict[str, str]]] = []
    for year in q4_years:
        path = f"/DatosBalanceAnt/{year}4/"
        resp = requests.get(
            JAXI_INDEX_URL,
            params={"type": "pcaxis", "path": path, "file": "inebase", "L": "0"},
            headers=HEADERS,
            timeout=30,
            verify=False,
        )
        resp.raise_for_status()
        parser = _LinkParser()
        parser.feed(resp.text)

        tables: dict[str, str] = {}
        for title, href in parser.links:
            if "Tabla.htm" not in href:
                continue
            m = re.search(r"file=(\d+)\.px", href)
            if not m:
                continue
            fid = m.group(1)
            tl = title.lower()
            if "comunidades" in tl:
                tables["ccaa"] = fid
            elif "provincias" in tl:
                tables["province"] = fid
            elif "municipios" in tl or "capitales" in tl:
                tables["municipality"] = fid
        if len(tables) != 3:
            raise ValueError(f"Edition {year}4: expected 3 tables, found {tables}")
        editions.append((year, tables))
        log.info("Edition %d Q4: %s", year, tables)
    return editions


def fetch_csv(edition_year: int, level_key: str, file_id: str, folder: Path, refresh: bool) -> Path:
    target = folder / f"{edition_year}4_{level_key}_{file_id}.csv"
    if refresh or not target.exists():
        url = JAXI_CSV_URL.format(file_id=file_id)
        partial = target.with_suffix(".csv.part")
        last_err: Exception | None = None
        for attempt in range(1, 4):
            log.info("Downloading %s (attempt %d)", url, attempt)
            try:
                with requests.get(url, headers=HEADERS, stream=True, timeout=(15, 30), verify=False) as resp:
                    resp.raise_for_status()
                    with partial.open("wb") as fh:
                        for chunk in resp.iter_content(chunk_size=1 << 16):
                            fh.write(chunk)
                partial.rename(target)
                return target
            except Exception as err:
                partial.unlink(missing_ok=True)
                last_err = err
                log.warning("Download attempt %d failed for %s: %s", attempt, url, err)
        raise RuntimeError(f"Failed to download {url}") from last_err
    return target


def _read_jaxi_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, sep=";", dtype=str, keep_default_na=False, encoding="utf-8-sig")
    geo_col, type_col, period_col, val_col = df.columns[:4]
    out = pd.DataFrame(
        {
            "geo": df[geo_col].str.strip(),
            "crime_label": df[type_col].str.strip(),
            "period_label": df[period_col].str.strip(),
            "value": parse_ine_values(df[val_col].str.strip()),
        }
    )
    # Keep only full-year enero-diciembre rows (20244 has 'enero--diciembre', 20214 prov has 'Enero-diiciembre')
    years = out["period_label"].str.extract(r"(?i)enero-+di+ciembre\s+(\d{4})", expand=False)
    out = out[years.notna()].copy()
    out["period"] = years[years.notna()].astype("int64")
    out["crime_type"] = out["crime_label"].map(map_crime_type)
    out = out[out["crime_type"].notna() & out["value"].notna()].copy()
    return out[["geo", "period", "crime_type", "value"]]


def build_lookups() -> tuple[dict[str, str], dict[str, str], dict[tuple[str, str], str], set[str]]:
    ccaa_df = pd.read_parquet(DATA_DIR / "processed/autonomous_communities/autonomous_communities.parquet", columns=["ine_code", "name"])
    prov_df = pd.read_parquet(DATA_DIR / "processed/provinces/provinces.parquet", columns=["ine_code", "name"])
    mun_df = pd.read_parquet(DATA_DIR / "processed/municipalities/municipalities.parquet", columns=["ine_code", "name"])

    ccaa_map: dict[str, str] = {}
    for code, name in ccaa_df.itertuples(index=False):
        for v in _article_variants(name):
            ccaa_map[v] = code
    ccaa_map.update(
        {
            "asturias principado de": "03",
            "balears illes": "04",
            "castilla la mancha": "08",
            "comunitat valenciana": "10",
            "madrid comunidad de": "13",
            "murcia region de": "14",
            "navarra comunidad foral de": "15",
            "pais vasco": "16",
            "rioja la": "17",
            "ciudad autonoma de ceuta": "18",
            "ciudad autonoma de melilla": "19",
            "ceuta": "18",
            "melilla": "19",
        }
    )

    prov_map: dict[str, str] = {}
    for code, name in prov_df.itertuples(index=False):
        for v in _article_variants(name):
            prov_map[v] = code
    prov_map.update(
        {
            "araba alava": "01",
            "alava": "01",
            "alicante alacant": "03",
            "balears illes": "07",
            "illes balears": "07",
            "castellon castello": "12",
            "coruna a": "15",
            "a coruna": "15",
            "gipuzkoa": "20",
            "guipuzcoa": "20",
            "rioja la": "26",
            "la rioja": "26",
            "palmas las": "35",
            "las palmas": "35",
            "santa cruz de tenerife": "38",
            "s c de tenerife": "38",
            "valencia valencia": "46",
            "bizkaia": "48",
            "vizcaya": "48",
            "ceuta": "51",
            "melilla": "52",
        }
    )

    mun_map: dict[tuple[str, str], str] = {}
    valid_muns = set(mun_df["ine_code"])
    for code, name in mun_df.itertuples(index=False):
        prov = code[:2]
        for v in _article_variants(name):
            mun_map.setdefault((prov, v), code)
    # Explicit SES naming aliases observed across 2017-2023 editions
    ses_aliases = {
        ("03", "elche"): "03065",
        ("03", "san vicente del raspeig"): "03122",
        ("03", "villajoyosa"): "03139",
        ("03", "la vila joiosa"): "03139",
        ("03", "javea"): "03082",
        ("03", "xabia"): "03082",
        ("07", "palma de mallorca"): "07040",
        ("07", "palma"): "07040",
        ("07", "ibiza"): "07026",
        ("07", "eivissa"): "07026",
        ("07", "mahon"): "07032",
        ("07", "mao"): "07032",
        ("07", "mao mahon"): "07032",
        ("07", "santa eulalia del rio"): "07054",
        ("36", "cangas"): "36008",
        ("07", "ciudadela"): "07015",
        ("07", "ciutadella de menorca"): "07015",
        ("08", "hospitalet de llobregat"): "08101",
        ("08", "l hospitalet de llobregat"): "08101",
        ("08", "prat de llobregat"): "08169",
        ("08", "el prat de llobregat"): "08169",
        ("08", "sant cugat del valles"): "08205",
        ("12", "castellon de la plana"): "12040",
        ("12", "castello de la plana"): "12040",
        ("12", "burriana"): "12032",
        ("12", "borriana"): "12032",
        ("12", "villarreal"): "12135",
        ("12", "vila real"): "12135",
        ("12", "vall d uixo"): "12126",
        ("12", "la vall d uixo"): "12126",
        ("15", "coruna"): "15030",
        ("15", "a coruna"): "15030",
        ("17", "figueres"): "17066",
        ("17", "gerona"): "17079",
        ("20", "san sebastian"): "20069",
        ("20", "donostia"): "20069",
        ("20", "donostia san sebastian"): "20069",
        ("20", "mondragon"): "20055",
        ("20", "arrasate"): "20055",
        ("20", "renteria"): "20067",
        ("20", "errenteria"): "20067",
        ("20", "irun"): "20045",
        ("25", "lerida"): "25120",
        ("30", "torre pacheco"): "30037",
        ("30", "los alcazares"): "30902",
        ("31", "pamplona"): "31201",
        ("31", "pamplona iruna"): "31201",
        ("31", "valle de egues"): "31086",
        ("31", "egues"): "31086",
        ("33", "oviedo"): "33044",
        ("33", "gijon"): "33024",
        ("35", "palmas de gran canaria"): "35016",
        ("35", "las palmas de gran canaria"): "35016",
        ("35", "san bartolome de tirajana"): "35019",
        ("35", "santa lucia de tirajana"): "35022",
        ("35", "santa lucia"): "35022",
        ("38", "san cristobal de la laguna"): "38023",
        ("38", "la laguna"): "38023",
        ("38", "puerto de la cruz"): "38028",
        ("38", "granadilla de abona"): "38017",
        ("38", "los realejos"): "38031",
        ("38", "la orotava"): "38026",
        ("46", "sagunto"): "46220",
        ("46", "sagunt"): "46220",
        ("46", "alcira"): "46017",
        ("46", "alzira"): "46017",
        ("46", "jativa"): "46145",
        ("46", "xativa"): "46145",
        ("46", "torrente"): "46244",
        ("46", "torrent"): "46244",
        ("46", "eliana"): "46116",
        ("46", "l eliana"): "46116",
        ("46", "pobla de vallbona"): "46202",
        ("46", "la pobla de vallbona"): "46202",
        ("48", "guecho"): "48044",
        ("48", "getxo"): "48044",
        ("48", "baracaldo"): "48013",
        ("48", "barakaldo"): "48013",
        ("48", "santurce"): "48082",
        ("48", "santurtzi"): "48082",
        ("48", "leioa"): "48054",
        ("48", "sestao"): "48084",
        ("01", "vitoria"): "01059",
        ("01", "vitoria gasteiz"): "01059",
        ("01", "llodio"): "01036",
        ("01", "laudio"): "01036",
    }
    mun_map.update(ses_aliases)
    return ccaa_map, prov_map, mun_map, valid_muns


def parse_municipality_table(
    df: pd.DataFrame,
    prov_map: dict[str, str],
    mun_map: dict[tuple[str, str], str],
    valid_muns: set[str],
) -> tuple[pd.DataFrame, list[str]]:
    """
    Resolves municipalities from a SES `*9012.csv` table.
    - 2024+ editions provide 5-digit INE codes directly (`04003 Adra`).
    - 2017-2023 editions list `- Municipio de <Name>` nested under `Provincia de <Name>` rows.
    """
    # Map each unique geo string in order of appearance so province context is preserved
    unique_geos = list(dict.fromkeys(df["geo"]))
    geo_to_code: dict[str, str] = {}
    unmatched: list[str] = []
    current_prov: str | None = None

    uniprovincial_ccaa = {
        "asturias principado de": "33",
        "balears illes": "07",
        "cantabria": "39",
        "madrid comunidad de": "28",
        "murcia region de": "30",
        "navarra comunidad foral de": "31",
        "rioja la": "26",
    }

    for g in unique_geos:
        # 1. Direct 5-digit INE code
        m5 = re.match(r"^(\d{5})\s+", g)
        if m5:
            code = m5.group(1)
            if code in valid_muns:
                geo_to_code[g] = code
            else:
                unmatched.append(g)
            continue

        # 2. Province context header
        mp = re.match(r"(?i)^Provincia\s+de\s+(.+)$", g)
        if mp:
            pname = mp.group(1).strip()
            current_prov = None
            for v in _article_variants(pname):
                if v in prov_map:
                    current_prov = prov_map[v]
                    break
            continue

        gn = _norm(g)
        # Uniprovincial CCAA headers (no separate 'Provincia de ...' row)
        if gn in uniprovincial_ccaa:
            current_prov = uniprovincial_ccaa[gn]
            continue

        # Ceuta & Melilla are single-municipality autonomous cities (51001 / 52001)
        if gn in ("ciudad autonoma de ceuta", "ceuta"):
            current_prov = "51"
            geo_to_code[g] = "51001"
            continue
        if gn in ("ciudad autonoma de melilla", "melilla"):
            current_prov = "52"
            geo_to_code[g] = "52001"
            continue

        # 3. Legacy '- Municipio de ...' row (including SES typo 'Municipo de Villanueva de la Cañada')
        mm = re.match(r"^-?\s*Municipi?o\s+de\s+(.+)$", g, re.I)
        if not mm:
            continue
        mname = mm.group(1).strip()
        resolved = None
        if current_prov:
            for v in _article_variants(mname):
                if (current_prov, v) in mun_map:
                    resolved = mun_map[(current_prov, v)]
                    break
            # Try stripping leading/trailing articles or matching substring uniquely within province
            if resolved is None:
                vn = _norm(mname)
                # Strip leading article
                vn_no_art = re.sub(r"^(el|la|los|las|l|es|sa|o|a|os|as)\s+", "", vn)
                if (current_prov, vn_no_art) in mun_map:
                    resolved = mun_map[(current_prov, vn_no_art)]
        if resolved:
            geo_to_code[g] = resolved
        else:
            unmatched.append(f"{current_prov}:{g}")

    out = df[df["geo"].isin(geo_to_code)].copy()
    out["code"] = out["geo"].map(geo_to_code)
    return out[["code", "period", "crime_type", "value"]], unmatched


def run(refresh: bool = False) -> None:
    version = date.today().isoformat()
    raw = raw_dir(PIPELINE, f"crime-{version}")
    editions = discover_q4_editions()
    ccaa_map, prov_map, mun_map, valid_muns = build_lookups()

    # Keep the latest Q4 edition's rows for each (level, period, crime_type, code) so consolidated
    # prior-year revisions and 19-indicator schemas (e.g. 2019 & 2021 from 20224) supersede older ones.
    by_level: dict[str, dict[tuple[str, int, str], float]] = {
        "country": {},
        "autonomous_community": {},
        "province": {},
        "municipality": {},
    }
    country_from_prov: dict[tuple[int, str], float] = {}
    downloaded_meta: list[dict] = []
    unmatched_all: dict[int, list[str]] = {}
    edition_sources: dict[int, int] = {}

    for edition_year, tables in editions:
        # 1. CCAA + Country table (*9010)
        p_ccaa = fetch_csv(edition_year, "ccaa", tables["ccaa"], raw, refresh)
        downloaded_meta.append({"edition": f"{edition_year}Q4", "level": "ccaa", "file_id": tables["ccaa"], "file": p_ccaa.name, "bytes": p_ccaa.stat().st_size, "sha256": sha256(p_ccaa)})
        df_ccaa = _read_jaxi_csv(p_ccaa)
        for geo, period, ctype, val in df_ccaa.itertuples(index=False):
            gn = _norm(geo)
            if gn == "total nacional":
                by_level["country"][("es", int(period), ctype)] = float(val)
                edition_sources[int(period)] = edition_year
            elif "extranjero" in gn or "fuera de espana" in gn:
                continue
            else:
                code = None
                for v in _article_variants(geo):
                    if v in ccaa_map:
                        code = ccaa_map[v]
                        break
                if code is None:
                    raise ValueError(f"Edition {edition_year}4 CCAA unmatched: {geo!r}")
                by_level["autonomous_community"][(code, int(period), ctype)] = float(val)

        # 2. Province table (*9011)
        p_prov = fetch_csv(edition_year, "province", tables["province"], raw, refresh)
        downloaded_meta.append({"edition": f"{edition_year}Q4", "level": "province", "file_id": tables["province"], "file": p_prov.name, "bytes": p_prov.stat().st_size, "sha256": sha256(p_prov)})
        df_prov = _read_jaxi_csv(p_prov)
        for geo, period, ctype, val in df_prov.itertuples(index=False):
            gn = _norm(geo)
            if gn == "total nacional":
                country_from_prov[(int(period), ctype)] = float(val)
                continue
            if "extranjero" in gn or "fuera de espana" in gn:
                continue
            code = None
            for v in _article_variants(geo):
                if v in prov_map:
                    code = prov_map[v]
                    break
            if code is None:
                raise ValueError(f"Edition {edition_year}4 Province unmatched: {geo!r}")
            by_level["province"][(code, int(period), ctype)] = float(val)

        # 3. Municipality table (*9012)
        p_mun = fetch_csv(edition_year, "municipality", tables["municipality"], raw, refresh)
        downloaded_meta.append({"edition": f"{edition_year}Q4", "level": "municipality", "file_id": tables["municipality"], "file": p_mun.name, "bytes": p_mun.stat().st_size, "sha256": sha256(p_mun)})
        df_mun_raw = _read_jaxi_csv(p_mun)
        df_mun, unmatched = parse_municipality_table(df_mun_raw, prov_map, mun_map, valid_muns)
        if unmatched:
            unmatched_all[edition_year] = unmatched
            log.warning("Edition %d Q4 unmatched municipalities (%d): %s", edition_year, len(unmatched), unmatched[:10])
        for code, period, ctype, val in df_mun.itertuples(index=False):
            by_level["municipality"][(code, int(period), ctype)] = float(val)

    # Assemble Parquet frames
    frames: dict[str, pd.DataFrame] = {}
    for level in ["municipality", "province", "autonomous_community", "country"]:
        records = [
            {"code": code, "period": period, "crime_type": ctype, "value": val}
            for (code, period, ctype), val in by_level[level].items()
        ]
        df = pd.DataFrame(records)
        df["period"] = df["period"].astype("int64")
        df["value"] = df["value"].astype("float64")
        df["origin"] = "published"
        df.insert(0, "entity_id", COUNTRY_ID if level == "country" else entity_ids(df["code"], level))
        frames[level] = df[["entity_id", "code", "period", "crime_type", "value", "origin"]].sort_values(
            ["entity_id", "period", "crime_type"], ignore_index=True
        )
        log.info("%s: %d rows, %d entities, %d periods", level, len(df), df["entity_id"].nunique(), df["period"].nunique())

    # Cross-check: Total Nacional in *9010 vs *9011
    c_df = frames["country"]
    c_cmp = [
        abs(val - country_from_prov[(int(per), ct)])
        for per, ct, val in c_df[["period", "crime_type", "value"]].itertuples(index=False)
        if (int(per), ct) in country_from_prov
    ]
    check_country = {
        "level": "country",
        "compared": len(c_cmp),
        "mismatches": sum(1 for d in c_cmp if d > 0.5),
        "max_difference": max(c_cmp) if c_cmp else 0.0,
    }
    # Cross-check: conventional + cybercrime == total at country level (where both exist)
    piv = c_df.pivot(index="period", columns="crime_type", values="value")
    both = piv.dropna(subset=["conventional", "cybercrime", "total"])
    conv_diff = (both["conventional"] + both["cybercrime"] - both["total"]).abs()
    check_breakdown = {
        "level": "country_breakdown",
        "compared": int(len(both)),
        "mismatches": int((conv_diff > 0.5).sum()),
        "max_difference": float(conv_diff.max()) if len(conv_diff) else 0.0,
    }
    log.info("Checks: %s | %s", check_country, check_breakdown)

    folder = output_dir(PIPELINE) / DATASET
    counts = write_levels(frames, folder)
    periods = sorted(int(p) for p in frames["country"]["period"].unique())

    meta = {
        "dataset": DATASET,
        "retrieved_at": version,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": {
            "kind": "ses_jaxipx",
            "publisher": "Ministerio del Interior (SES)",
            "url": PORTAL_URL,
            "edition_by_year": {str(k): f"{v}Q4" for k, v in sorted(edition_sources.items())},
            "files": downloaded_meta,
        },
        "periods": {"min": periods[0], "max": periods[-1], "count": len(periods)},
        "rows": counts,
        "entities": {level: int(frame["entity_id"].nunique()) for level, frame in frames.items()},
        "unmatched_municipalities": unmatched_all,
        "checks": [check_country, check_breakdown],
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    log.info("Wrote %s (%s)", folder, counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ministerio del Interior annual Q4 Criminality Balance (2016-2025).")
    parser.add_argument("--refresh", action="store_true", help="Re-download raw CSV files even if cached.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.refresh)
