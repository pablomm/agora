# Aggregated Cadastral Statistics

Annual municipal cadastral statistics from the Directorate General for Cadastre (*Dirección General
del Catastro*, Ministerio de Hacienda), covering **Territorio Común** (~7,600 municipalities;
excludes País Vasco and Navarra, which manage their own foral cadastres), from 2012 to 2026.

```sh
python pipelines/cadastre_stats/cadastre_agg.py   # ~30 s; 45 Excel files (~105 MB total)
```

Needs the `provinces` pipeline (provinces → autonomous communities) and the `municipalities`
pipeline (for code validation).

## Datasets

| Dataset | Values | Levels | Periods | Breakdown |
|---|---|---|---|---|
| `cadastre_urban_uses` | Urban properties and cadastral value (€) | municipality → province → autonomous community → Spain (Territorio Común) | 2012–2026 | `urban_use`, `cadastre_urban_metric` |
| `cadastre_parcels` | Urban parcels (total, vacant plots, built) | municipality → province → autonomous community → Spain (Territorio Común) | 2012–2026 | `cadastre_parcel_type` |
| `cadastre_revision` | Latest urban valuation revision year | municipality | 2012, 2014, 2016–2026 | `cadastre_revision_metric` |
| `cadastre_rural` | Rural area (ha) and cadastral value (€) | municipality → province → autonomous community → Spain (Territorio Común) | 2012–2026 | `cadastre_rural_metric` |

## Processing notes

- **Territorial coverage**: All four datasets cover Territorio Común only. Province, autonomous
  community and country aggregates sum Territorio Común municipalities and exclude Álava (`01`),
  Bizkaia (`48`), Gipuzkoa (`20`), and Navarra (`31`).
- **Pre-merger municipalities**: Catastro still publishes `15026`/`15063` (Cesuras / Oza dos Ríos)
  and `36011`/`36012` (Cerdedo / Cotobade) separately through 2026. The pipeline aggregates them
  into their current INE codes (`15902` Oza-Cesuras and `36902` Cerdedo-Cotobade; taking `max` for
  `ULT_REVISION`) so 100% of municipalities match Agora's gazetteer.
- **Urban uses & suppression**: `other` properties are computed as `UURBANAS - sum(7 explicit uses)`
  so uses add up exactly to `total`. Catastro suppresses `V_CAT_*` when a municipality has fewer
  than 3 properties of a given use (up to 3 in 2012; none suppressed in 2013–2018); suppressed value
  cells are omitted rather than zero-filled.
- **Parcel totals in 2013–2014**: `PARCELAS2013.xls` and `PARCELAS2014.xls` omit pre-summed
  `CONST_URB` and `PARCELAS_URB` columns; per Catastro's `DetalleCampos.pdf`, they are computed
  exactly as `CONST_SC + CONST_CP + CONST_OTRAS` and `SOLAR_URB + CONST_URB`.
- **Rural unit harmonization**: `RUSTICA` changed units across editions:
  - 2012, 2013, 2015–2018: area in m² (÷ 10,000 → ha), value in €.
  - 2014 and 2019–2026: area in ha, value in thousands of € (× 1,000 → €).
- **Revision years**: `ULT_REVISION` is absent from `URBANA2013.xls` and `URBANA2015.xls`, and one
  corrupt record (`36057` with year `1` in 2014) is dropped.

## License

Dirección General del Catastro: statistical aggregates reused under Spain's Law 37/2007 on reuse of
public sector information ([legal notice](https://www.catastro.hacienda.gob.es/es-ES/avisolegal.html),
catalogued as [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)). Attribution:
"Elaboración propia con datos estadísticos de la Dirección General del Catastro."
