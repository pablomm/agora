# Public Organisms (DIR3 / FACe / Municipal Crosswalk)

Ingests canonical Spanish public-sector contracting and subsidizing organisms into
`investigation.sqlite` (`public_organisms`, `entity_aliases`, `investigation_fts`) and exports a
Parquet snapshot to `pipelines/data/processed/organisms/public_organisms.parquet`.

## Usage

```sh
# Live ingestion (municipios.csv + FACe DIR3 relations.csv)
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.organisms.run

# Smoke run with limit
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.organisms.run --limit 200

# Add local CTT DIR3 XLSX files
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.organisms.run \
  --from-local /path/to/Listado_Unidades_AGE.xlsx /path/to/Listado_Unidades_CCAA.xlsx
```

## Sources

| Source ID | Source | Format | Contents |
|---|---|---|---|
| `bquant_municipios` | `BquantFinance/Administracion-fuentes-publicas` (`datos/municipios.csv`) | CSV (UTF-8) | 8,132 municipalities linking INE code, DIR3 `L01...`, NIF, and NUTS3 |
| `dir3_face` | `proveedores.face.gob.es/api/v1/relations.csv` | CSV (`;`, UTF-8-SIG) | Active FACe OC / OG / UT units and `parent_dir3` hierarchy |
| `dir3_ctt` | CTT DIR3 (`Listado Unidades *.xlsx` via `--from-local`) | XLSX (calamine) | Official AGE / CCAA / EELL / University / Institutional DIR3 directories |
