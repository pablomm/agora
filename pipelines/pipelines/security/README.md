# Security (Criminality Balance)

Annual criminality statistics from the Spanish Ministry of the Interior (Secretaría de Estado de
Seguridad — Balance Trimestral de Criminalidad, Q4 full-year January–December), from 2016 to 2025.

```sh
python pipelines/security/crime_balance.py   # ~15 s; 27 jaxiPx CSV tables (~15 MB)
```

Needs the `autonomous_communities`, `provinces` and `municipalities` reference pipelines (and
`population_official` at query time for `crime_rate`).

## Dataset

| Dataset | Values | Levels | Periods | Breakdown |
|---|---|---|---|---|
| `crime_balance` | Recorded criminal offences (full year Jan–Dec) | municipality (>20k from 2021, >30k in 2016–2020), province, autonomous community, Spain | 2016–2025 (10 years) | `crime_type` (19 indicators) |

### Methodological notes

- **Why annual Q4 only:** SES quarterly balances are year-to-date cumulative (Q1 = 3 months,
  Q2 = 6 months, Q3 = 9 months, Q4 = 12 months). Ingesting only full-year Q4 balances as yearly
  periods (`2016`–`2025`) ensures annual counts and crime rates per 1,000 residents are strictly
  apples-to-apples across years.
- **Consolidated figures:** Each Q4 edition publishes the reference year and the revised prior year
  (and `20224` additionally republishes `2019` and `2021` under the 19-indicator taxonomy including
  cybercrime). For each year, the pipeline retains the most recent Q4 edition that publishes it.
- **Indicator coverage:** `total` and 13 specific conventional categories span all 10 years
  (`2016`–`2025`); `conventional`, `other_conventional`, `cybercrime`, `cyber_fraud`, and
  `other_cybercrime` span `2019` and `2021`–`2025`. Pre-2021 `Resto de infracciones penales`
  (which combined conventional remainder + cybercrime) is excluded so `other_conventional` has no
  series break.
- **Territorial coverage:** All four levels are ingested directly as published (`origin =
  "published"`). Municipalities over 20,000 inhabitants (427 in 2025, 431 unique across 2016–2025)
  are matched with zero unmatched entries (handling 5-digit INE codes in 2024–2025 and legacy
  name-only rows in 2017–2023). Offences recorded abroad (`En el extranjero`) are excluded from
  autonomous community and province tables.

## License

Ministerio del Interior (Secretaría de Estado de Seguridad), Portal Estadístico de Criminalidad
([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)).
