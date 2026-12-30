# Urban Indicators (`urban_indicators`)

Selected high-value indicators from INE's *Indicadores Urbanos* (European Urban Audit project, 2026 edition) for Spanish municipalities over 20,000 inhabitants (up to 434 cities) and Spain.

## Dataset

- **`urban_indicators`** (`urban_audit.py`): Combines four thematic Urban Audit tables (`69329` demography, `69330` housing & crime, `69333` urban land use, `69334` work commuting) at `municipality` and `country` levels, cross-checked against the dedicated national summary tables (`69308`, `69309`, `69312`, `69313`):
  - **Life expectancy at birth** (`life_expectancy_urban`, years, by sex; 106–126 cities 2015–2023 + Spain 2012–2023)
  - **Total fertility rate** (`urban_fertility_rate`, children per woman; 106–126 cities 2016–2024 + Spain 2012–2024)
  - **Urban land-use shares** (`urban_land_use_share`, %, 8 mutually exclusive land-use classes; 126 cities + Spain, 2014)
  - **Work commute mode share** (`commute_mode_share`, %, car / public transport / walking; 109 cities 2011 total, 126 cities 2021 by sex + Spain)
  - **Mean commute duration** (`commute_duration`, minutes; 109 cities 2011 total, 126 cities 2021 by sex + Spain)
  - **Average housing price** (`urban_housing_price`, €/m², all / flats / detached; 433 cities + Spain, 2010–2025)
  - **Monthly housing rent** (`urban_rent_monthly`, €, median / mean / Q1 / Q3; 409 cities + Spain, 2011–2024)
  - **Urban crime rate** (`urban_crime_rate`, per 1,000 residents, total / theft & robbery / sexual offences; 424 cities + Spain, 2016–2024)

Municipality names (INE publishes names without codes in Urban Audit) are normalised and matched uniquely to 5-digit INE codes in `municipalities.parquet`, disambiguating homonyms (`Arroyomolinos`, `Cieza`, `Mieres`, `Torrent`) and verifying all 434 matches against official 2024 population.

## Running

```bash
pipelines/.venv/bin/python pipelines/pipelines/urban_indicators/urban_audit.py
```

Pass `--refresh` to re-download today's raw CSVs from INE.
