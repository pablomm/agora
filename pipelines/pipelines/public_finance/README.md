# Public Finance (Local)

Municipal outstanding debt (*Deuda viva de los Ayuntamientos*) from the Ministry of Finance
(*Ministerio de Hacienda*, Central de Información Económico-Financiera / CDI), covering every
Spanish municipality on 31 December from 2008 to 2025.

```sh
python pipelines/public_finance/municipal_debt.py   # ~15 s; 18 annual Excel files (~35 MB total)
```

Needs the `provinces` pipeline (provinces → autonomous communities) and the `municipalities`
pipeline (for code validation). The per-capita variable uses `population_official` as denominator.

## Datasets

| Dataset | Values | Levels | Periods | Breakdown |
|---|---|---|---|---|
| `municipal_debt` | Outstanding municipal debt (€) | municipality → province → autonomous community → Spain | 2008–2025 | `public_finance_metric` (`debt`) |

## Processing notes

- **Units**: Source files report debt in thousands of euros (*miles de euros*). Every edition's
  header is verified to contain `miles`, and values are multiplied by 1,000 so the output is in
  euros (`€`).
- **Scope**: Covers municipal councils (*Ayuntamientos*) only. Provincial councils (*Diputaciones*),
  island councils (*Cabildos* / *Consejos Insulares*), and intermunicipal associations
  (*Mancomunidades*) are published in separate files and are not included here.
- **Rollup**: Province, autonomous community and Spain totals are aggregated from municipalities via
  `common.rollup.rollup`. Unallocated Banco de España reconciliation lines present in 2008–2010
  footers are excluded from the municipal rollup.
- **Historic municipalities**: Pre-merger codes (`15026` Cesuras and `15063` Oza dos Ríos through
  2013; `36011` Cerdedo and `36012` Cotobade through 2016) are kept as published in those years so
  they match `population_official` and roll up cleanly into provinces `15` and `36`.

Output: `data/processed/public_finance/municipal_debt/{level}.parquet` with `entity_id`, `code`,
`period`, `public_finance_metric`, `value` and `origin` (`published` for municipalities,
`aggregated` above). `meta.json` records per-year checksums, municipality counts and national totals.

## License

Ministerio de Hacienda: reuse under Spain's Law 37/2007 on reuse of public sector information
([legal notice](https://www.hacienda.gob.es/es-ES/Paginas/Avisolegal.aspx), catalogued as
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)). Attribution: "Elaboración propia con
datos del Ministerio de Hacienda (Deuda viva de las Entidades Locales)."
