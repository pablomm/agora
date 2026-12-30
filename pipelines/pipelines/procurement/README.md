# Public Procurement Pipeline (PLACSP + Pliegos + CCAA)

Ingests Spanish public procurement contracts, contracting organisms, awardees, and *pliegos*
(`tender_documents`: `PCAP`, `PPT`, `ACTA_ADJ`, `ANUNCIO`, `DOC_MOD`) into `investigation.sqlite`.

## Usage

```sh
# Bounded live smoke ingestion (PLACSP + CCAA)
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.procurement.run --limit 30

# Specific PLACSP feed with PDF/HTML pliego extraction
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.procurement.run \
  --source placsp_643 --limit 50 --parse-pliegos

# Specific CCAA (e.g. Catalunya)
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.procurement.run \
  --source cat_pscp --limit 100

# Replay local BquantFinance/licitaciones-espana Parquet or ZIP (verifies SHA256SUMS.txt)
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.procurement.run \
  --source licitaciones_espana --from-local /path/to/nacional_2025.zip
```

## Sources & CCAA Coverage

- **State & Aggregated:** `placsp_643` (State), `placsp_1044` (CCAA/Local aggregated), `placsp_1143` (Minor contracts), `licitaciones_espana` (Parquet releases).
- **Direct CCAA Adapters (with isolated error tracking):** `cat_pscp` (`ybgg-dgi6`), `cat_menores` (`qjue-2pk9`), `euskadi_proc`, `andalucia_proc`, `valencia_proc`, `aragon_proc`, `jcyl_proc`, `madrid_proc`, `larioja_proc`.
- **Statutory / PLACSP Coverage:** Remaining CCAA (`03`, `04`, `05`, `06`, `08`, `11`, `12`, `14`, `18`, `19`) via PLACSP `1044`/`1143` + `licitaciones-espana` Parquet ZIPs; `navarra_proc` (`15`) documents Ley Foral 2/2018 art. 102.3 quarterly PDF minor-contract reporting.
