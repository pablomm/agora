# Connectivity

Fixed broadband and mobile network coverage across Spain from SETELECO (Secretaría de Estado de
Telecomunicaciones e Infraestructuras Digitales, Ministerio para la Transformación Digital y de la
Función Pública).

```sh
python pipelines/connectivity/broadband.py   # ~5 s; ~6.5 MB Excel download
```

Needs the municipalities, provinces and autonomous communities pipelines for INE code validation.

## Datasets

| Dataset | Values | Levels | Periods | Breakdown |
|---|---|---|---|---|
| `broadband_coverage` | Share of cadastral dwellings covered (%) | municipality, province, autonomous community, Spain (all as published) | 2021–2025 (June) | `connectivity_tech` |

Source workbook: `Cobertura_BA_España_2021-2025_MUN_PROV_CCAA_Nacional_datosgob_DEF.xlsx`, using the
`%viviendas` sheets (`Municipio_%viviendas`, `Provincia_%viviendas`, `CCAA_%viviendas`,
`Nacional_%viviendas`). Starting in June 2021, SETELECO switched from singular-entity (ESP)
estimates to cadastral-parcel georeferenced dwelling coverage; the 2021–2025 workbook gives a
consistent 5-year series across all 8,132 current municipalities, 52 provinces, 19 autonomous
communities and Spain with zero missing cells.

### `connectivity_tech` values

- Fixed technologies: `ftth` (Fibra óptica FTTH), `hfc` (Cable HFC), `fixed_wireless` (Inalámbrico fijo) — 2021–2025.
- Fixed speed thresholds: `speed_30mbps` (≥30 Mbps), `speed_100mbps` (≥100 Mbps) — 2021–2025; `speed_1gbps` (≥1 Gbps) — 2022–2025.
- Mobile technologies: `mobile_4g` (4G), `mobile_5g` (5G) — 2021–2025; `mobile_5g_3500` (5G band 3.5 GHz) — 2023–2025.

Raw workbook proportions in `[0, 1]` are scaled to percentages in `[0, 100]` (rounded to 4 decimals).
All four levels are stored directly as published (`origin = published`) in
`data/processed/connectivity/broadband_coverage/{level}.parquet`.

## License

Public sector open data under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) per the
Ministry's [legal notice](https://digital.gob.es/portal-mtdfp/es/aviso-legal). Attribution:
"Secretaría de Estado de Telecomunicaciones e Infraestructuras Digitales (SETELECO), Ministerio para
la Transformación Digital y de la Función Pública."
