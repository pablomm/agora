# Territory indicators

Territorial typologies and physical/settlement geography for all 8,132 Spanish municipalities,
combining Eurostat's harmonised EU LAU–NUTS classification and IGN's Population Reference Geographic
Information (IGR Poblaciones / NGMEP).

```sh
python pipelines/territory_indicators/eurostat_lau.py   # ~5 s; ~20 MB Excel download
python pipelines/territory_indicators/ngmep.py          # ~20 s; ~8 MB compressed OGC API fetch
```

Needs the municipalities and provinces pipelines (for INE code validation and rollups).

## Datasets

| Dataset | Values | Levels | Periods | Breakdown |
|---|---|---|---|---|
| `eurostat_lau` | DEGURBA (1–3), coastal (0/1), FUA (0/1), Urban Audit city (0/1), surface area (km²) | municipality (`area_km2` also rolled up to province → autonomous community → Spain) | 2025 | `territory_indicator` |
| `ngmep_geography` | Capital altitude (m), population nuclei, singular entities | municipality (`population_nuclei` and `singular_entities` also rolled up to province → autonomous community → Spain) | 2025 | `geography_indicator` |

### `eurostat_lau`

From Eurostat GISCO's official LAU–NUTS correspondence workbook (`EU-27-LAU-2025-NUTS-2024.xlsx`,
sheet `ES`; reference population/area column `PERIOD = 2024`). All 8,132 five-digit LAU codes match
IGN's current municipalities 1-to-1:

- `degurba`: 1 = Cities (254), 2 = Towns and suburbs (1,088), 3 = Rural areas (6,790).
- `coastal`: 1 = Coastal (776), 0 = Inland (7,356).
- `in_fua`: 1 = In a Functional Urban Area (1,996), 0 = Outside (6,136); determined from non-empty
  `FUA ID` (avoids one stray `FUA_NAME` value on `03045` Bolulla with an empty `FUA ID`).
- `in_city`: 1 = Urban Audit city (254), 0 = Not (7,878); determined from non-empty `CITY ID`.
- `area_km2`: `TOTAL AREA (m2) / 1e6`, summed to provinces, autonomous communities and Spain
  (504,757.98 km²; excludes the 81 shared territories without a municipality INE code).

### `ngmep_geography`

CNIG's bulk NGMEP ZIP on `centrodedescargas.cnig.es` requires an interactive browser session, so
this pipeline queries IGN's open OGC API Features directly (`https://api-features.ign.es`,
collections `nuc` and `opob` of `spaign_IGR_Poblaciones`, which exposes the same NGMEP / INE
Nomenclátor settlement layer without authentication):

- `altitude_m`: Altitude of the municipal capital above sea level (m), rounded to 0.1 m. Taken from
  the IGN-flagged municipal capital (`capital[3] == '1'`) in `nuc` (8,056 municipalities) or `opob`
  (54 municipalities). For the 22 municipalities without a capital flag in IGN, uses the matching or
  most populous nucleus in `nuc` (17) or the matching/median settlement in `opob` (5). Ranges from
  1.7 m to 1,685.3 m (median 662.3 m).
- `population_nuclei`: Official INE population nuclei (`nuc`) per municipality (37,497 nationwide;
  33 purely disseminated municipalities have 0 nuclei). Rolled up to province, autonomous community
  and Spain.
- `singular_entities`: Distinct 9-digit INE singular population entity codes (`codine[:9]`,
  excluding `0000` non-INE toponyms) across `nuc` and `opob` (60,433 nationwide; 2 purely
  disseminated Barcelona municipalities — `08111` and `08216` — have only `000000` codes in `opob`).
  Rolled up to province, autonomous community and Spain.

## Licenses

- Eurostat: [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) per Eurostat's
  [copyright notice](https://ec.europa.eu/eurostat/web/main/help/copyright-notice). Attribution:
  "© European Union, 1995–2026 (Eurostat, GISCO LAU–NUTS 2025)."
- IGN: [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) per IGN's
  [license terms](https://www.ign.es/resources/licencia/Condiciones_licenciaUso_IGN.pdf).
  Attribution: "CC BY 4.0 ign.es".
