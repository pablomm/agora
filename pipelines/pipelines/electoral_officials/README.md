# Electoral Lists & Public Officials (`electoral_officials`)

Ingests political candidacy lists and administrative public officials into `investigation.sqlite`:

1. **Electoral Lists (`electoral.py`)**:
   - Pure-Python parser for Spanish Ministry of Interior `infoelectoral` fixed-width `.DAT` files (`03` candidaturas and `04` candidatos, directly or inside `.zip` archives).
   - CSV/JSON electoral candidate lists and BOE candidacy proclamation XML parser.
   - Loads `electoral_candidacies` linked to `people` and `territories`.
2. **Public Officials (`officials.py`)**:
   - BOE Section II.A (`boe_events` / live BOE II.A XML appointees & cessations).
   - Catalunya Socrata open-data datasets (`x9au-abcn` *Alts càrrecs*, `62n8-i8x7` *Directius del sector públic*, `ut3h-wvbc` *Directius d'entitats subvencionades*).
   - Portal de Transparencia AGE exports (`retribuciones` and post-cessation `autorizaciones_ind`).

## Usage

```bash
cd /Users/pablomm/Documents/Proyectos/agora/pipelines
.venv/bin/python -m pipelines.electoral_officials.run --source catalunya --limit 100
.venv/bin/python -m pipelines.electoral_officials.run --source electoral --from-local /path/to/infoelectoral.zip
```
