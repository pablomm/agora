# Investigation Parquet Snapshots & Catalogue Registration

Exports normalized relational tables from `investigation.sqlite` into typed Parquet snapshots under
`pipelines/data/processed/investigation/` with `.meta.json` provenance, declared in `catalog.json`
as `reference` datasets under `CC-BY-4.0` for `agora_api.catalog.build`.

## Usage

```sh
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.investigation.export
/Users/pablomm/Documents/Proyectos/agora/api/.venv/bin/python -m agora_api.catalog.build
```
