import type { ExplorerTab, InvestigationSubview } from './types'

export type InvestigationRoute =
  | { subview: 'alerts' }
  | { subview: 'alert'; alertId: string }
  | { subview: 'explorer'; tab?: ExplorerTab }
  | { subview: 'dossier'; kind: string; id: string }
  | { subview: 'links'; nodeType?: string; nodeId?: string; maxHops?: number }
  | { subview: 'coverage' }

const EXPLORER_TABS = new Set<string>(['contracts', 'subsidies', 'companies', 'electoral', 'organisms'])

/** Parse `#investigation...` hash URLs; returns undefined for `#`, `#dataset/...`, `#license/...`. */
export function investigationRouteOf(hash: string): InvestigationRoute | undefined {
  if (!hash.startsWith('#investigation')) return undefined
  const raw = hash.slice('#investigation'.length)
  const [pathPart, queryPart] = raw.split('?')
  const cleanPath = pathPart.replace(/^\/+|\/+$/g, '')
  const segments = cleanPath ? cleanPath.split('/').map((s) => decodeURIComponent(s)) : []
  const params = new URLSearchParams(queryPart ?? '')

  if (segments.length === 0 || (segments[0] === 'alerts' && segments.length === 1)) {
    return { subview: 'alerts' }
  }
  if (segments[0] === 'alerts' && segments.length >= 2) {
    return { subview: 'alert', alertId: segments.slice(1).join('/') }
  }
  if (segments[0] === 'explorer') {
    const tab = segments[1] && EXPLORER_TABS.has(segments[1]) ? (segments[1] as ExplorerTab) : undefined
    return { subview: 'explorer', tab }
  }
  if (segments[0] === 'entities' && segments.length >= 3) {
    return { subview: 'dossier', kind: segments[1], id: segments.slice(2).join('/') }
  }
  if (segments[0] === 'links') {
    const nodeType = segments[1] || params.get('node_type') || undefined
    const nodeId = segments.length >= 3 ? segments.slice(2).join('/') : params.get('node_id') || undefined
    const hopsParam = Number(params.get('max_hops'))
    const maxHops = Number.isFinite(hopsParam) && hopsParam >= 1 && hopsParam <= 3 ? hopsParam : undefined
    return { subview: 'links', nodeType, nodeId, maxHops }
  }
  if (segments[0] === 'coverage') {
    return { subview: 'coverage' }
  }
  return { subview: 'alerts' }
}

export const investigationHref = (subview: InvestigationSubview = 'alerts'): string => {
  if (subview === 'alerts') return '#investigation'
  if (subview === 'explorer') return '#investigation/explorer'
  if (subview === 'links') return '#investigation/links'
  if (subview === 'coverage') return '#investigation/coverage'
  return '#investigation'
}

export const alertDetailHref = (alertId: string): string => `#investigation/alerts/${encodeURIComponent(alertId)}`

export const explorerTabHref = (tab: ExplorerTab): string => `#investigation/explorer/${encodeURIComponent(tab)}`

export const entityDossierHref = (kind: string, id: string): string =>
  `#investigation/entities/${encodeURIComponent(kind)}/${encodeURIComponent(id)}`

export const weakLinksHref = (nodeType?: string, nodeId?: string, maxHops = 2): string => {
  if (!nodeType || !nodeId) return '#investigation/links'
  const params = new URLSearchParams({
    node_type: nodeType,
    node_id: nodeId,
    max_hops: String(maxHops),
  })
  return `#investigation/links?${params.toString()}`
}

export function navigateHash(hash: string): void {
  window.location.hash = hash
}

/** Map alert_evidence_records table names to dossier entity kinds when entity_type is omitted. */
export function dossierKindForRecord(recordTable: string, entityType?: string | null): string | undefined {
  if (entityType && ['organism', 'company', 'person', 'contract', 'subsidy', 'boe_event', 'territory'].includes(entityType)) {
    return entityType
  }
  const map: Record<string, string> = {
    public_organisms: 'organism',
    companies: 'company',
    people: 'person',
    contracts: 'contract',
    subsidies: 'subsidy',
    boe_events: 'boe_event',
    territories: 'territory',
  }
  return map[recordTable]
}

export const CCAA_OPTIONS: { code: string; name: string }[] = [
  { code: '01', name: 'Andalucía' },
  { code: '02', name: 'Aragón' },
  { code: '03', name: 'Principado de Asturias' },
  { code: '04', name: 'Illes Balears' },
  { code: '05', name: 'Canarias' },
  { code: '06', name: 'Cantabria' },
  { code: '07', name: 'Castilla y León' },
  { code: '08', name: 'Castilla-La Mancha' },
  { code: '09', name: 'Cataluña' },
  { code: '10', name: 'Comunitat Valenciana' },
  { code: '11', name: 'Extremadura' },
  { code: '12', name: 'Galicia' },
  { code: '13', name: 'Comunidad de Madrid' },
  { code: '14', name: 'Región de Murcia' },
  { code: '15', name: 'Comunidad Foral de Navarra' },
  { code: '16', name: 'País Vasco' },
  { code: '17', name: 'La Rioja' },
  { code: '18', name: 'Ceuta' },
  { code: '19', name: 'Melilla' },
]

export function ccaaName(code: string | null | undefined): string {
  if (!code) return 'Estado / Nacional'
  return CCAA_OPTIONS.find((c) => c.code === code)?.name ?? `CCAA ${code}`
}

const currencyFmt = new Intl.NumberFormat('es-ES', {
  style: 'currency',
  currency: 'EUR',
  maximumFractionDigits: 0,
})

const currencyDecimalsFmt = new Intl.NumberFormat('es-ES', {
  style: 'currency',
  currency: 'EUR',
  maximumFractionDigits: 2,
})

export function formatEuros(amount: number | null | undefined): string {
  if (amount === null || amount === undefined || Number.isNaN(amount)) return '—'
  return Math.abs(amount) >= 100 ? currencyFmt.format(amount) : currencyDecimalsFmt.format(amount)
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString('es-ES', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function formatDateShort(iso: string | null | undefined): string {
  if (!iso) return '—'
  if (/^\d{4}-\d{2}-\d{2}$/.test(iso)) {
    const [y, m, d] = iso.split('-')
    return `${d}/${m}/${y}`
  }
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleDateString('es-ES', { day: '2-digit', month: 'short', year: 'numeric' })
}

export function parseJsonSafe<T>(raw: unknown, fallback: T): T {
  if (raw === null || raw === undefined) return fallback
  if (typeof raw !== 'string') return raw as T
  try {
    return JSON.parse(raw) as T
  } catch {
    return fallback
  }
}
