# Business Dynamics (`business_dynamics`)

Quarterly municipal business demography (CODEM) and CNAE-2025 active companies (DIRCE) from INE.

## Datasets

- **`business_demography_codem`** (`codem.py`): INE experimental *Coyuntura Demográfica de Empresas (CODEM)*, tables `82132` (employer legal units) and `82139` (self-employed workers), 2026Q1–2026Q3. Publishes quarterly birth rate, death rate and net growth rate (%) at `municipality` and `country` levels. Quarters are encoded as closing-month integers (`202603`, `202606`, `202609`). Non-computable (`..`) cells are omitted without imputation.
- **`companies_cnae2025`** (`dirce_2025.py`): INE *Directorio Central de Empresas (DIRCE)*, table `82329` (2026, CNAE-2025). Active companies on 1 January 2026 by municipality and 11 CNAE-2025 activity groups (`municipality`, `province`, `autonomous_community`, `country`). Hidden municipal totals (<4 companies) and hidden activity breakdowns are imputed following the same capped-shares and province-mix method as legacy `businesses/dirce.py`.

## Running

```bash
pipelines/.venv/bin/python pipelines/pipelines/business_dynamics/codem.py
pipelines/.venv/bin/python pipelines/pipelines/business_dynamics/dirce_2025.py
```

Pass `--refresh` to re-download today's raw CSVs from INE.
