# Social Security (Affiliates & Pensions)

Municipal labour market affiliation and contributory pension statistics published by Spain's
Social Security administration (TGSS and INSS).

```sh
python pipelines/social_security/affiliates.py   # ~25 s; 35 monthly XLSX files (~18 MB)
python pipelines/social_security/pensions.py     # ~20 s; 14 quarterly XLSX files (~18 MB)
```

Needs the `provinces` and `municipalities` reference pipelines (`ccaa_code` mapping and official
5-digit INE municipality gazetteer).

## Datasets

| Dataset | Values | Levels | Periods | Breakdown |
|---|---|---|---|---|
| `ss_affiliates` | Active Social Security affiliates (last day of month) | municipality, province, autonomous community, Spain | 2024-01 – 2026-11 (35 months) | `ss_regime` |
| `ss_pensions` | Contributory pensions in force, total monthly EUR & mean monthly EUR | municipality → province → autonomous community → Spain | 2021-10 – 2025-01 (14 quarters: Jan, Apr, Jul, Oct) | `pension_measure` |

### `ss_affiliates` (TGSS)

- Scrapes all available monthly Excel workbooks (`MuniMMYYYY`, including revised suffixes like
  `Muni0226R` and 2-digit year names like `Muni1026`) from the TGSS municipal affiliation portal.
- Dimensions (`ss_regime`): `total`, `general`, `self_employed` (RETA), `agriculture`, `domestic`,
  `sea`, `coal`.
- **Statistical secrecy (no fabrication):**
  - Individual regime cells masked as `<5` at municipal level are omitted.
  - Where a municipality has any `<5` regime cell, TGSS publishes `TOTAL` as an exact lower bound
    `>=N` (sum of known regimes + 1 per `<5` cell). Exact totals are stored with
    `origin = "published"` and `>=N` lower bounds are stored as `N` with `origin = "lower_bound"`.
  - Provinces and Spain use TGSS's published `PROVINCIAL` and `NACIONAL` rows (which include
    `NO DISTRIBUIDOS (*)` such as non-professional caregivers). Whenever a single province in a
    month has `<5` in a regime (e.g. Ceuta in agriculture), its exact count is derived from
    `NACIONAL - sum(other 51 provinces)` (`origin = "derived"`). Autonomous communities are summed
    from the 52 provinces (`origin = "aggregated"`).

### `ss_pensions` (INSS)

- Discovers all quarterly municipal Excel workbooks (`MUYYYYMM.xlsx`) across 2021–2025 from INSS
  (`EST23/2575` → `Pensiones contributivas en vigor` → `Por municipio (trimestral)`).
- Parses all 52 provincial sheets (including País Vasco and Navarra), skipping the index,
  territorial summary and combined list sheets.
- 2024–2025 workbooks include 5-digit INE municipality codes directly; 2021–2023 workbooks carry
  municipality names only and are matched deterministically (0 unmatched names across all 14
  quarters) using INSS's 2024–2025 naming table and Agora's municipal gazetteer.
- Municipalities suppressed for statistical secrecy (`S.E.`, <5 pensions or complementary cells),
  `Municipio desconocido` and `Residentes en el extranjero` are omitted without imputation.
- Additive `pensions_count` and `pensions_total_eur` are rolled up from `municipality` to
  `province`, `autonomous_community` and `country`, and exact `mean_pension_eur`
  (`pensions_total_eur / pensions_count`) is computed at every level.

## License

Tesorería General de la Seguridad Social (TGSS) and Instituto Nacional de la Seguridad Social
(INSS), Spanish public sector open data ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)).
