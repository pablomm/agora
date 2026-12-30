# Demography & Vital Events (`demography_vital`)

Annual municipal migration balances and vital statistics from INE.

## Datasets

- **`migrations_emcr`** (`emcr.py`): INE *Estadística de Migraciones y Cambios de Residencia (EMCR)*, table `69767` (2021–2025). Total, external and internal migration balances by municipality and sex (`municipality`, `province`, `autonomous_community`, `country`). Zero statistical-secrecy suppressions; municipal balances sum exactly to provinces, provinces to Spain, and external + internal to total.
- **`vital_events_mnp`** (`mnp.py`): INE *Movimiento Natural de la Población (MNP)* municipal summary, table `82140` (1996–2025). Live births, deaths, natural population change (`crecimiento vegetativo`), marriages and late fetal deaths for every municipality, rolled up to provinces, autonomous communities and Spain. Historically merged municipalities are kept in their active years so aggregated totals stay exact.

## Running

```bash
pipelines/.venv/bin/python pipelines/pipelines/demography_vital/emcr.py
pipelines/.venv/bin/python pipelines/pipelines/demography_vital/mnp.py
```

Pass `--refresh` to re-download today's raw CSV from INE.
