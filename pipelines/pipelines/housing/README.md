# Housing

Housing market and rental datasets that aren't in the census pipelines: tourist rentals (INE),
actual rental prices (MIVAU SERPAVI), repeat-rent inflation index (INE IPVA), notarised housing
transactions (MIVAU), and appraised free-market housing values (MIVAU).

```sh
python pipelines/housing/tourist_dwellings.py  # ~1 min; ~100 MB (13 Excel files, 4 INE tables)
python pipelines/housing/serpavi.py            # ~15 s; ~71 MB (1 Excel workbook)
python pipelines/housing/ipva.py               # ~2 s; 4 INE CSV tables
python pipelines/housing/transactions.py       # ~10 s; ~34 MB (5 MIVAU .xls tables)
python pipelines/housing/appraised_value.py    # ~3 s; ~4 MB (1 MIVAU .xls workbook, 86 sheets)
```

Needs the provinces and municipalities pipelines (for province → autonomous community rollups,
sanity checks, and MIVAU municipality-name matching).

## Datasets

| Dataset | Values | Levels | Periods | Breakdown |
|---|---|---|---|---|
| `tourist_dwellings` | Tourist dwellings, their beds, and their share of all dwellings (%) | section → district → municipality → province → autonomous community → Spain | 2020-08 – 2026-05 (biannual) | `tourist_measure` (`dwellings`, `beds`, `share`) |
| `rent_prices_serpavi` | Median/P25/P75 rent (€/m² and €/month), surface (m²), witnesses | section → district → municipality → province → autonomous community | 2011 – 2024 (yearly) | `housing_type`, `rent_metric` |
| `rent_index_ipva` | Repeat-rent price index (2015 = 100) and annual % change | district → municipality → province → autonomous community → Spain | 2011 – 2024 (yearly) | `housing_type`, `ipva_measure` |
| `housing_transactions` | Quarterly count of notarised housing sales | municipality → province → autonomous community → Spain | 2004-03 – 2026-09 (quarterly) | `transaction_type` (`total`, `free`, `protected`, `new`, `second_hand`) |
| `housing_appraised_value` | Quarterly mean appraised value of free-market housing (€/m²) | municipality (>25,000 inhabitants) | 2005-03 – 2026-06 (quarterly) | `dwelling_age` (`total`, `up_to_5y`, `over_5y`) |

## Notes by dataset

### `tourist_dwellings` (INE experimental)

Periods are months (`202605`): February and August until 2024, then November 2024 and May and
November since. Every level is kept as INE publishes it (`origin = published`), with no imputation:

- **Sections and districts**: one Excel file per period on `exp_viv_turistica_descarga.htm`
  (`tabla5_{MONTH}{YEAR}.xlsx`).
- **Municipalities**: tables 39363 (dwellings, beds) and 39366 (share).
- **Provinces, communities and Spain**: tables 39364 and 39365.
- Counts add up exactly from sections to Spain in every period (checked in `meta.json`).
- **Sections are each period's**: 2011 census boundaries until Feb 2023, 2021 boundaries since.
- **The share** divides by census dwellings (2011 until Aug 2023, 2021 since) and is hidden where
  the census counted few dwellings.

### `rent_prices_serpavi` (MIVAU SERPAVI)

Yearly 2011–2024 workbook (`2026-03_09_bd_SERPAVI_2011-2024 - DEFINITIVO WEB_v2.xlsx`) built by
MIVAU from IRPF Modelo 100 returns linked to Cadastre, on 2021 census section boundaries.

- Every level is kept as published (`origin = published`); medians and quartiles cannot be summed
  to Spain.
- **Territorial coverage**: common-regime territories cover 2011–2024; Navarre joins in 2021,
  Gipuzkoa in 2022, and Álava, Bizkaia and the Basque Country aggregate in 2024. Units with too
  few witnesses are hidden by MIVAU.
- **Checks**: witness counts match province totals identically across all 1,362 section-province
  comparisons and all 486 province-CCAA comparisons. One known MIVAU source quirk exists in the
  `Municipios` sheet (`50275 Valmadrid`, 2022, `BI_ALVHEPCO_TVC_22 = 103.3832`, a stray float);
  recorded in `meta.json`.

### `rent_index_ipva` (INE experimental, op. 432)

Yearly 2011–2024 repeat-rent index (base 2015 = 100) and annual % change (2012–2024), built from
AEAT tax returns and Cadastre (excludes Basque Country and Navarre).

- **Tables**: `59056` (Spain & CCAA), `59058` (provinces), `59060` (718 municipalities >10k;
  `"Resto <provincia>"` aggregates excluded), `59061` (378 districts of provincial capitals with data).
- **Housing type breakdown**: `total`, `collective` and `single_family` are published for Spain,
  communities and provinces; municipalities and districts publish `total` only.
- `Total Nacional` is verified to match identically across all four tables.

### `housing_transactions` (MIVAU Boletín Estadístico)

Quarterly counts of notarised housing transactions from five `.xls` spreadsheets (`34010210`
total, `34010220` free-market, `34010230` protected/VPO, `34010240` new, `34010250` second-hand),
from Q1 2004 onward.

- **Periods**: encoded as quarter-end `YYYYMM` (`Q1 → 03`, `Q2 → 06`, `Q3 → 09`, `Q4 → 12`).
- **Municipality matching**: MIVAU publishes names without INE codes; all 8,131 municipality rows
  match 1-to-1 to INE's current municipality gazetteer (only `48916 Usansolo`, created late 2023,
  is not yet separated by MIVAU). Province, autonomous community and country are rolled up by sum
  (`origin = aggregated`).
- **Source arithmetic check**: 99.997% of 739,055 municipality-quarter cells satisfy
  `total == free + protected` and `total == new + second_hand`; 22 known source quirks (mostly
  Álava Q1 2014) are preserved as published and logged in `meta.json`.

### `housing_appraised_value` (MIVAU Boletín Estadístico)

Quarterly mean appraised value of free-market housing (`€/m²`) in municipalities over 25,000
inhabitants from `35103500.xls` (86 sheets, `T1A2005` through `T2A2026`).

- **Periods**: encoded as quarter-end `YYYYMM` (`200503`–`202606`).
- **Breakdown**: 2005–2009 publishes `total` only; Q1 2010 onward adds `up_to_5y` and `over_5y`.
- **Municipality level only**: values are weighted `€/m²` means for >25k municipalities (306
  municipalities across the full history) and cannot be rolled up. Cells marked `'n.r'`
  (non-representative) are omitted without imputation.

## License

- **INE** (`tourist_dwellings`, `rent_index_ipva`): [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
  per its [legal notice](https://ine.es/dyngs/AYU/index.htm?cid=125). Attribution: "Elaboración propia
  con datos extraídos del sitio web del INE: www.ine.es". Experimental statistics are flagged by
  INE as not yet meeting the quality standards of official ones.
- **MIVAU** (`rent_prices_serpavi`, `housing_transactions`, `housing_appraised_value`):
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) per MIVAU's
  [legal notice](https://www.mivau.gob.es/aviso-legal). Attribution: "Ministerio de Vivienda y
  Agenda Urbana (MIVAU)".
