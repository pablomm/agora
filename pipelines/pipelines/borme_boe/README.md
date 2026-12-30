# BOE & BORME Ingestion + De-anonymization (`borme_boe`)

Ingests official Spanish gazettes and corporate registry acts into `investigation.sqlite`:

1. **BOE (`boe_events.py`)**: Queries `https://www.boe.es/datosabiertos/api/boe/sumario/{YYYYMMDD}` and document XML (`xml.php?id=...`) for Sections `2A` (Nombramientos), `3` (Subvenciones/Convenios/Otras disposiciones), and `5A` (Contratación del Sector Público), resolving `public_organisms` and `territories`.
2. **BORME (`borme.py`)**: Queries `https://www.boe.es/datosabiertos/api/borme/sumario/{YYYYMMDD}` and parses Section A XML (`xml.php?id=...`) and PDF (`pypdf`) for `Constitución`, `Capital`, `Domicilio`, `Disolución`/`Extinción`, `Situación concursal`, `Nombramientos`, `Ceses/Dimisiones`, and `Revocaciones`. Also supports importing `BquantFinance/licitaciones-espana` `borme_empresas_pub.parquet` and `borme_cargos_pub.parquet` via `--from-parquet`.
3. **De-anonymization (`deanonymize.py`)**: Resolves `borme_2024` SHA-256 pseudonymized person hashes (`sha256(f"borme_2024:{NAME.strip().upper()}")[:16]`) using:
   - **`boe_pdf_xml_match`**: Fetches official BORME XML/PDF for the referenced `pdf_filename` / `num_entrada`, verifies `borme_2024_hash(candidate) == borme_persona_hash`, and merges into canonical `pers:norm:...` via `InvestigationLoader.merge_person`.
   - **`hash_lookup_verified`**: Matches against known `people`, `electoral_candidacies`, and `public_officials` (including Spanish name/surname permutations) and flags `homonym_risk` when ambiguous.

## Usage

```bash
cd /Users/pablomm/Documents/Proyectos/agora/pipelines
.venv/bin/python -m pipelines.borme_boe.run --source all --days 3 --limit 50
.venv/bin/python -m pipelines.borme_boe.run --source parquet --from-parquet /path/to/borme_parquet_dir
```
