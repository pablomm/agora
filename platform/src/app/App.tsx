import type { Map as MaplibreMap } from 'maplibre-gl'
import { useCallback, useEffect, useMemo, useState } from 'react'
import { CatalogFilters } from '../catalog/CatalogFilters'
import { CatalogPage } from '../catalog/CatalogPage'
import { catalogEntries, NO_FILTERS, routeOf, type CatalogFilters as CatalogFilterState } from '../catalog/entries'
import { ActivityBar } from '../components/ActivityBar'
import { BoundariesMenu } from '../components/BoundariesMenu'
import { DetailPanel } from '../components/DetailPanel'
import { Header } from '../components/Header'
import { Legend } from '../components/Legend'
import { SettingsMenu } from '../components/SettingsMenu'
import { Sidebar } from '../components/Sidebar'
import { api, facetFor, facetsAt, investigationApi, periodFor, yearBefore, type Catalog, type Choices, type Observations, type Place, type Variable } from '../data/api'
import { InvestigationPage } from '../investigation/InvestigationPage'
import { InvestigationSidebar } from '../investigation/InvestigationSidebar'
import { investigationRouteOf, navigateHash, type InvestigationRoute } from '../investigation/routes'
import type { InvestigationFilters, InvestigationSummary } from '../investigation/types'
import { activeLevel, classBreaks, LAYER_LEVEL, minZoomFor, unitFromPlace, type Choropleth, type SelectedUnit } from '../map/boundaries'
import { MainMap } from '../map/MainMap'
import { MapControls } from '../map/MapControls'
import { useZoom } from '../map/useZoom'
import { MapView } from '../sidebar/MapView'
import type { ViewId } from '../sidebar/views'
import { loadSettings, saveSettings, type BoundaryLayer } from './settings'
import { setThemeMode, useTheme } from './theme'

/** Boundary layers with statistics, from the most detailed. */
const DATA_LAYERS: BoundaryLayer[] = ['census_sections', 'census_districts', 'municipalities', 'provinces', 'autonomous_communities']

/** The layer to paint a variable on: the one shown, or the finest coarser one with data when it has none there. */
function finestWithData(variable: Variable, shown: BoundaryLayer): BoundaryLayer {
  // Layers without statistics in the automatic sequence (parcels) are finer than sections.
  const start = Math.max(0, DATA_LAYERS.indexOf(shown))
  return DATA_LAYERS.slice(start).find((layer) => facetsAt(variable, LAYER_LEVEL[layer]!).length > 0) ?? shown
}

/** The catalogue page the address opens (#dataset/{id}, #license/{id}). */
const routeInHash = () => routeOf(window.location.hash)
/** The investigation view the address opens (#investigation...). */
const invRouteInHash = () => investigationRouteOf(window.location.hash)

/** A variable with nothing picked yet: its default options and source (one object, so effects see no change). */
const NO_PICK: { choices: Choices; facet?: string; change?: boolean } = { choices: {} }

export default function App() {
  const [settings, setSettings] = useState(loadSettings)
  // The page in the main area (the map, the catalogue or investigation), and the sidebar's panel, if open.
  const [page, setPage] = useState<ViewId>(() => (invRouteInHash() ? 'investigation' : routeInHash() ? 'catalog' : 'map'))
  const [view, setView] = useState<ViewId | undefined>(() => (invRouteInHash() ? 'investigation' : routeInHash() ? 'catalog' : 'map'))
  // A dataset's or license's page, from the address: links set it, and back and forward follow it.
  const [route, setRoute] = useState(routeInHash)
  const [invRoute, setInvRoute] = useState<InvestigationRoute>(() => invRouteInHash() ?? { subview: 'alerts' })
  useEffect(() => {
    const follow = () => {
      const nextInv = invRouteInHash()
      if (nextInv) {
        setInvRoute(nextInv)
        setPage('investigation')
        setView('investigation')
        return
      }
      const next = routeInHash()
      setRoute(next)
      if (next) setPage('catalog')
    }
    window.addEventListener('hashchange', follow)
    return () => window.removeEventListener('hashchange', follow)
  }, [])

  const [invFilters, setInvFilters] = useState<InvestigationFilters>({ ccaa: '', scope: '' })
  const [invRefreshToken, setInvRefreshToken] = useState(0)
  const [invSummaryState, setInvSummaryState] = useState<{
    token: number
    data?: InvestigationSummary
    failed?: boolean
  }>()
  const refreshInvestigation = useCallback(() => setInvRefreshToken((n) => n + 1), [])

  useEffect(() => {
    if (page !== 'investigation') return
    let cancelled = false
    investigationApi
      .summary()
      .then((res) => {
        if (!cancelled) setInvSummaryState({ token: invRefreshToken, data: res })
      })
      .catch(() => {
        if (!cancelled) setInvSummaryState((prev) => ({ token: invRefreshToken, data: prev?.data, failed: true }))
      })
    return () => {
      cancelled = true
    }
  }, [page, invRefreshToken])

  const invSummary = invSummaryState?.data
  const invSummaryError = Boolean(invSummaryState?.token === invRefreshToken && invSummaryState?.failed)
  const [map, setMap] = useState<MaplibreMap>()
  // The unit clicked on the map (or found by search), open in the detail panel.
  const [selected, setSelected] = useState<SelectedUnit>()
  const closeDetail = useCallback(() => setSelected(undefined), [])

  useEffect(() => {
    saveSettings(settings)
    setThemeMode(settings.theme)
  }, [settings])

  // The catalogue: which variables there are, at which levels and years.
  const [catalog, setCatalog] = useState<Catalog>()
  const [catalogFailed, setCatalogFailed] = useState(false)
  useEffect(() => {
    api.catalog().then(setCatalog, () => setCatalogFailed(true))
  }, [])
  const entries = useMemo(() => catalog && catalogEntries(catalog), [catalog])
  const [catalogFilters, setCatalogFilters] = useState<CatalogFilterState>(NO_FILTERS)

  // The data layer: a variable painted on the boundary layer the map shows, in a year.
  const [variableId, setVariableId] = useState<string>()
  const [period, setPeriod] = useState<number>()
  // Each variable keeps its options and source while others are shown.
  const [picks, setPicks] = useState<Record<string, { choices: Choices; facet?: string; change?: boolean }>>({})
  const pick = (variableId && picks[variableId]) || NO_PICK
  const updatePick = (change: Partial<typeof pick>) => variableId && setPicks({ ...picks, [variableId]: { ...pick, ...change } })
  const zoom = useZoom(map)
  const variable = catalog?.variables.find((item) => item.id === variableId)
  const zoomLayer = zoom === undefined ? undefined : activeLevel(settings.boundaries, zoom)
  // In automatic mode, zooming in past the data layer's finest level keeps that level on the map
  // (municipal registers at district zoom show municipalities).
  const layer = settings.boundaries === 'auto' && variable && zoomLayer ? finestWithData(variable, zoomLayer) : zoomLayer
  const level = layer ? LAYER_LEVEL[layer] : undefined
  const mapSettings = layer && layer !== zoomLayer ? { ...settings, boundaries: layer } : settings
  const facet = variable && level ? facetFor(variable, level, pick.facet) : undefined
  const covered = facet && level ? [...(facet.coverage[level] ?? [])].sort((a, b) => b - a) : []
  // A one-off source (the 2021 census) has no year before to change from.
  const canChange = covered.some((item) => covered.includes(yearBefore(item)))
  const change = Boolean(pick.change) && canChange
  // A change needs the year before: the first year can't show one.
  const years = change ? covered.filter((item) => covered.includes(yearBefore(item))) : covered
  const shown = facet && level ? periodFor(facet, level, period) : undefined
  const year = shown !== undefined && change && !years.includes(shown) ? years[0] : shown
  const choices = pick.choices

  const request =
    variable && level && facet && year !== undefined ? `${variable.id}|${level}|${year}|${facet.id}|${JSON.stringify(choices)}|${change}` : undefined
  const [observations, setObservations] = useState<{ key: string; data?: Observations }>()
  useEffect(() => {
    if (!request || !variable || !level || !facet || year === undefined) return
    let current = true
    api.observations(variable.id, level, year, facet.id, choices, change).then(
      (data) => current && setObservations({ key: request, data }),
      () => current && setObservations({ key: request }),
    )
    return () => {
      current = false
    }
    // The request key covers the choices.
  }, [request, variable, level, facet, year, choices, change])
  const ready = observations?.key === request ? observations : undefined
  // Changes go both ways: a diverging scale.
  const palette = change ? 'diverging' : (variable?.palette ?? 'sequential')

  const choropleth = useMemo<Choropleth | undefined>(
    () =>
      layer && ready?.data
        ? {
            layer,
            values: ready.data.values,
            breaks: classBreaks(Object.values(ready.data.values), ready.data.stats.quantiles, palette),
            palette,
            change: Boolean(ready.data.change),
            label: ready.data.label,
            unit: ready.data.unit,
            period: ready.data.period,
          }
        : undefined,
    [layer, ready, palette],
  )
  const theme = useTheme()
  const basemap = settings.basemap === 'satellite' ? 'satellite' : theme
  const levelLabel = level && catalog?.levels.find((item) => item.id === level)?.label
  const legendStatus = !facet ? 'unavailable' : !ready ? 'loading' : ready.data ? 'ready' : 'failed'

  /** A place found by search: the map fits it and its panel opens. */
  const goTo = useCallback(
    (place: Place) => {
      if (map && place.west !== null && place.south !== null && place.east !== null && place.north !== null) {
        map.fitBounds(
          [
            [place.west, place.south],
            [place.east, place.north],
          ],
          { padding: 60, maxZoom: 13, duration: 900 },
        )
      }
      setSelected(unitFromPlace(place.id, place.level, place.name))
    },
    [map],
  )

  return (
    <div className="app">
      <ActivityBar
        active={page}
        onSelect={(id) => {
          // The page shown toggles its panel; another page opens with its own.
          if (id === page) setView(view === id ? undefined : id)
          else {
            setPage(id)
            setView(id)
            if (id === 'investigation' && !window.location.hash.startsWith('#investigation')) {
              navigateHash('#investigation')
            }
          }
        }}
      />
      {view === 'investigation' && (
        <Sidebar viewId={view} onClose={() => setView(undefined)}>
          <InvestigationSidebar
            activeSubview={invRoute.subview}
            filters={invFilters}
            onFiltersChange={setInvFilters}
            summary={invSummary}
            summaryError={invSummaryError}
            onSweepComplete={refreshInvestigation}
          />
        </Sidebar>
      )}
      {view === 'catalog' && (
        <Sidebar viewId={view} onClose={() => setView(undefined)}>
          <CatalogFilters catalog={catalog} catalogFailed={catalogFailed} entries={entries?.[catalogFilters.tab] ?? []} filters={catalogFilters} onChange={setCatalogFilters} />
        </Sidebar>
      )}
      {view === 'map' && (
        <Sidebar viewId={view} onClose={() => setView(undefined)}>
          <MapView
            catalog={catalog}
            catalogFailed={catalogFailed}
            variableId={variableId}
            onVariable={setVariableId}
            onMeasure={(id) => {
              // The other measure takes what's picked here (options it lacks fall back to its default).
              setPicks({ ...picks, [id]: pick })
              setVariableId(id)
            }}
            years={years}
            period={period}
            onPeriod={setPeriod}
            choices={choices}
            onChoices={(next) => updatePick({ choices: next })}
            facets={variable && level ? facetsAt(variable, level) : []}
            facetId={facet?.id}
            onFacet={(id) => updatePick({ facet: id })}
            change={change}
            canChange={canChange}
            onChange={(next) => updatePick({ change: next })}
          />
        </Sidebar>
      )}
      {page === 'investigation' && (
        <InvestigationPage
          route={invRoute}
          filters={invFilters}
          refreshToken={invRefreshToken}
          onSummaryRefresh={refreshInvestigation}
        />
      )}
      {page === 'catalog' && (
        <CatalogPage
          catalog={catalog}
          catalogFailed={catalogFailed}
          entries={entries}
          filters={catalogFilters}
          onChange={setCatalogFilters}
          route={route}
          onShowOnMap={(id) => {
            setVariableId(id)
            setPage('map')
            setView('map')
          }}
        />
      )}
      {/* Hidden, not unmounted, while the catalogue is shown: the map keeps its view and tiles. */}
      <main className="map-area" hidden={page !== 'map'}>
        <MainMap settings={mapSettings} selected={selected} onSelect={setSelected} choropleth={choropleth} onReady={setMap} />
        <div className="top-left">
          <Header onPlace={goTo} />
        </div>
        <div className="top-right">
          <SettingsMenu settings={settings} onChange={setSettings} />
          <BoundariesMenu mode={settings.boundaries} onChange={(boundaries) => setSettings({ ...settings, boundaries })} map={map} />
          {map && <MapControls map={map} minZoom={minZoomFor(settings.boundaries)} />}
        </div>
        {variable && (
          <div className="bottom-left">
            <Legend variable={variable} basemap={basemap} palette={palette} levelLabel={levelLabel} observations={ready?.data} status={legendStatus} />
          </div>
        )}
      </main>
      {selected && page === 'map' && <DetailPanel unit={selected} catalog={catalog} variableId={variableId} choices={choices} facetId={pick.facet} period={period} onClose={closeDetail} />}
    </div>
  )
}
