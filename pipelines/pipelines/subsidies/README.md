# Public Subsidies Pipeline (BDNS + CCAA)

Ingests Spanish public subsidies and grants into `investigation.sqlite` (`subsidies`,
`public_organisms`, `companies`, `people`, `investigation_fts`).

## Usage

```sh
# Bounded live smoke ingestion (BDNS + CCAA)
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.subsidies.run --limit 30

# BDNS only, filtered to a specific CCAA (e.g. '09' Catalunya)
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.subsidies.run \
  --source bdns --ccaa 09 --limit 50

# Catalunya RAISC (preserves codi_bdns cross-key and masked natural-person rows)
/Users/pablomm/Documents/Proyectos/agora/pipelines/.venv/bin/python -m pipelines.subsidies.run \
  --source cat_raisc --limit 50
```

## Sources

- `bdns_api`: `https://www.infosubvenciones.es/bdnstrans/api/` (`/concesiones/busqueda` and `/convocatorias/busqueda` across `ESTATAL`, `AUTONOMICA`, `LOCAL`).
- `cat_raisc`: Catalunya RAISC Socrata (`s9xt-n979`).
- `andalucia_sub`, `valencia_sub`, `euskadi_sub`: Regional open-data adapters with per-CCAA error isolation and BDNS `AUTONOMICA` coverage across all 17 CCAA + Ceuta & Melilla.
