import { AlertDetailView } from './AlertDetailView'
import { AlertsView } from './AlertsView'
import { CoverageView } from './CoverageView'
import { DossierView } from './DossierView'
import { ExplorerView } from './ExplorerView'
import type { InvestigationRoute } from './routes'
import type { InvestigationFilters } from './types'
import { WeakLinksView } from './WeakLinksView'

interface Props {
  route: InvestigationRoute
  filters: InvestigationFilters
  refreshToken: number
  onSummaryRefresh: () => void
}

export function InvestigationPage({ route, filters, refreshToken, onSummaryRefresh }: Props) {
  return (
    <main className="catalog-page investigation-page">
      <div className="inv-content">
        {route.subview === 'alerts' && (
          <AlertsView refreshToken={refreshToken} onSummaryRefresh={onSummaryRefresh} />
        )}
        {route.subview === 'alert' && (
          <AlertDetailView alertId={route.alertId} onSummaryRefresh={onSummaryRefresh} />
        )}
        {route.subview === 'explorer' && <ExplorerView tab={route.tab} filters={filters} />}
        {route.subview === 'dossier' && <DossierView kind={route.kind} id={route.id} />}
        {route.subview === 'links' && (
          <WeakLinksView
            nodeType={route.nodeType}
            nodeId={route.nodeId}
            maxHops={route.maxHops}
          />
        )}
        {route.subview === 'coverage' && (
          <CoverageView refreshToken={refreshToken} onSummaryRefresh={onSummaryRefresh} />
        )}
      </div>
    </main>
  )
}
