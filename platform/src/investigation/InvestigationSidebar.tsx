import { useEffect, useState } from 'react'
import { copy } from '../app/copy'
import { investigationApi } from '../data/api'
import {
  alertDetailHref,
  CCAA_OPTIONS,
  entityDossierHref,
  formatDateTime,
  investigationHref,
} from './routes'
import type {
  InvestigationFilters,
  InvestigationSubview,
  InvestigationSummary,
  SearchHit,
} from './types'

interface Props {
  activeSubview: InvestigationSubview
  filters: InvestigationFilters
  onFiltersChange: (next: InvestigationFilters) => void
  summary: InvestigationSummary | undefined
  summaryError: boolean
  onSweepComplete: () => void
}

export function InvestigationSidebar({
  activeSubview,
  filters,
  onFiltersChange,
  summary,
  summaryError,
  onSweepComplete,
}: Props) {
  const [searchQuery, setSearchQuery] = useState('')
  const [searchState, setSearchState] = useState<{
    key: string
    items: SearchHit[]
    failed?: boolean
  }>()

  const [agentPrompt, setAgentPrompt] = useState('')
  const [investigateOnline, setInvestigateOnline] = useState(true)
  const [runningAgents, setRunningAgents] = useState(false)
  const [agentNotice, setAgentNotice] = useState<{ kind: 'ok' | 'error'; text: string }>()

  const trimmedSearch = searchQuery.trim()
  const searchKey = trimmedSearch.length >= 2 ? `${trimmedSearch}|${filters.ccaa}` : undefined

  useEffect(() => {
    if (!searchKey || !trimmedSearch) return
    let cancelled = false
    const timer = window.setTimeout(() => {
      investigationApi
        .search({ q: trimmedSearch, ccaa: filters.ccaa || undefined, limit: 12 })
        .then((res) => {
          if (!cancelled) setSearchState({ key: searchKey, items: res.items })
        })
        .catch(() => {
          if (!cancelled) setSearchState({ key: searchKey, items: [], failed: true })
        })
    }, 240)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [searchKey, trimmedSearch, filters.ccaa])

  const searching = Boolean(searchKey && searchState?.key !== searchKey)
  const searchFailed = Boolean(searchKey && searchState?.key === searchKey && searchState.failed)
  const searchHits = searchKey && searchState?.key === searchKey ? searchState.items : []

  const handleRunAgents = async () => {
    if (runningAgents) return
    setRunningAgents(true)
    setAgentNotice(undefined)
    try {
      const res = await investigationApi.runAgents({
        prompt: agentPrompt.trim() || undefined,
        investigate: investigateOnline,
        async_run: false,
        max_scripts: 6,
        max_alerts_to_investigate: investigateOnline ? 5 : 0,
      })
      if (res.status === 'running' && res.run_id) {
        setAgentNotice({ kind: 'ok', text: copy.investigation.sidebar.runAsyncStarted(res.run_id) })
      } else {
        setAgentNotice({
          kind: 'ok',
          text: copy.investigation.sidebar.runSuccess(
            Number(res.alerts_emitted ?? 0),
            Number(res.scripts_generated ?? 0),
          ),
        })
      }
      onSweepComplete()
    } catch (err) {
      setAgentNotice({
        kind: 'error',
        text: err instanceof Error ? `${copy.investigation.sidebar.runError} (${err.message})` : copy.investigation.sidebar.runError,
      })
    } finally {
      setRunningAgents(false)
    }
  }

  const navItems: { id: InvestigationSubview; label: string; href: string; badge?: number }[] = [
    {
      id: 'alerts',
      label: copy.investigation.nav.alerts,
      href: investigationHref('alerts'),
      badge: summary?.counts.alerts_new,
    },
    { id: 'explorer', label: copy.investigation.nav.explorer, href: investigationHref('explorer') },
    { id: 'links', label: copy.investigation.nav.links, href: investigationHref('links') },
    { id: 'coverage', label: copy.investigation.nav.coverage, href: investigationHref('coverage') },
  ]

  const isCurrentNav = (id: InvestigationSubview) =>
    activeSubview === id || (id === 'alerts' && activeSubview === 'alert')

  const counts = summary?.counts

  return (
    <div className="inv-sidebar">
      <div className="inv-sidebar-section">
        <span className="inv-sidebar-heading">{copy.investigation.sidebar.navigation}</span>
        <nav className="inv-nav" aria-label={copy.investigation.sidebar.navigation}>
          {navItems.map((item) => (
            <a
              key={item.id}
              href={item.href}
              className={`inv-nav-link${isCurrentNav(item.id) ? ' is-active' : ''}`}
              aria-current={isCurrentNav(item.id) ? 'page' : undefined}
            >
              <span>{item.label}</span>
              {item.badge !== undefined && item.badge > 0 && (
                <span className="inv-nav-badge">{item.badge}</span>
              )}
            </a>
          ))}
        </nav>
      </div>

      <div className="inv-sidebar-section">
        <label className="inv-sidebar-heading" htmlFor="inv-fts-search">
          {copy.investigation.sidebar.searchLabel}
        </label>
        <div className="layers-search">
          <svg className="search-icon" viewBox="0 0 24 24" width="14" height="14" aria-hidden="true">
            <circle cx="10.5" cy="10.5" r="6" fill="none" stroke="currentColor" strokeWidth="2" />
            <path d="m15 15 5 5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>
          <input
            id="inv-fts-search"
            type="search"
            placeholder={copy.investigation.sidebar.searchPlaceholder}
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
          />
        </div>
        {searchQuery.trim().length === 1 && (
          <p className="inv-sidebar-hint">{copy.investigation.sidebar.searchMin}</p>
        )}
        {searching && <p className="inv-sidebar-hint">{copy.investigation.loading}</p>}
        {searchFailed && <p className="inv-sidebar-hint">{copy.investigation.unavailableApi}</p>}
        {searchQuery.trim().length >= 2 && !searching && !searchFailed && searchHits.length === 0 && (
          <p className="inv-sidebar-hint">{copy.investigation.sidebar.searchEmpty}</p>
        )}
        {searchHits.length > 0 && (
          <ul className="inv-search-hits">
            {searchHits.map((hit) => {
              const href =
                hit.entity_kind === 'alert'
                  ? alertDetailHref(hit.entity_id)
                  : entityDossierHref(hit.entity_kind, hit.entity_id)
              return (
                <li key={`${hit.entity_kind}:${hit.entity_id}`}>
                  <a href={href} className="inv-search-hit" onClick={() => setSearchQuery('')}>
                    <span className="inv-hit-kind">
                      {copy.investigation.entityKinds[hit.entity_kind] ?? hit.entity_kind}
                    </span>
                    <strong>{hit.title}</strong>
                    {hit.subtitle && <small>{hit.subtitle}</small>}
                  </a>
                </li>
              )
            })}
          </ul>
        )}
      </div>

      <div className="inv-sidebar-section">
        <span className="inv-sidebar-heading">{copy.investigation.sidebar.filters}</span>
        <label className="option-control">
          <span className="option-label">{copy.investigation.sidebar.ccaa}</span>
          <select
            value={filters.ccaa}
            onChange={(e) => onFiltersChange({ ...filters, ccaa: e.target.value })}
          >
            <option value="">{copy.investigation.sidebar.allCcaa}</option>
            {CCAA_OPTIONS.map((c) => (
              <option key={c.code} value={c.code}>
                {c.name}
              </option>
            ))}
          </select>
        </label>
        <label className="option-control">
          <span className="option-label">{copy.investigation.sidebar.scope}</span>
          <select
            value={filters.scope}
            onChange={(e) =>
              onFiltersChange({ ...filters, scope: e.target.value as InvestigationFilters['scope'] })
            }
          >
            <option value="">{copy.investigation.sidebar.allScopes}</option>
            {Object.entries(copy.investigation.sidebar.scopes).map(([id, label]) => (
              <option key={id} value={id}>
                {label}
              </option>
            ))}
          </select>
        </label>
      </div>

      <div className="inv-sidebar-section inv-agent-box">
        <span className="inv-sidebar-heading">{copy.investigation.sidebar.agents}</span>
        <textarea
          className="inv-prompt-input"
          rows={2}
          placeholder={copy.investigation.sidebar.promptPlaceholder}
          value={agentPrompt}
          onChange={(e) => setAgentPrompt(e.target.value)}
          disabled={runningAgents}
        />
        <label className="filter-option inv-checkbox">
          <input
            type="checkbox"
            checked={investigateOnline}
            onChange={(e) => setInvestigateOnline(e.target.checked)}
            disabled={runningAgents}
          />
          <span>{copy.investigation.sidebar.investigateOnline}</span>
        </label>
        <button
          type="button"
          className="inv-primary-btn"
          onClick={handleRunAgents}
          disabled={runningAgents}
        >
          {runningAgents ? copy.investigation.sidebar.running : copy.investigation.sidebar.runNow}
        </button>
        {agentNotice && (
          <p className={`inv-notice ${agentNotice.kind === 'error' ? 'is-error' : 'is-ok'}`}>
            {agentNotice.text}
          </p>
        )}
      </div>

      <div className="inv-sidebar-section">
        <span className="inv-sidebar-heading">{copy.investigation.sidebar.metrics}</span>
        {summaryError && <p className="inv-sidebar-hint">{copy.investigation.unavailableApi}</p>}
        {counts && (
          <>
            <dl className="inv-mini-stats">
              <div>
                <dt>{copy.investigation.sidebar.stats.alerts}</dt>
                <dd>{counts.alerts_total.toLocaleString('es-ES')}</dd>
              </div>
              <div>
                <dt>{copy.investigation.sidebar.stats.contracts}</dt>
                <dd>{counts.contracts.toLocaleString('es-ES')}</dd>
              </div>
              <div>
                <dt>{copy.investigation.sidebar.stats.subsidies}</dt>
                <dd>{counts.subsidies.toLocaleString('es-ES')}</dd>
              </div>
              <div>
                <dt>{copy.investigation.sidebar.stats.companies}</dt>
                <dd>{counts.companies.toLocaleString('es-ES')}</dd>
              </div>
              <div>
                <dt>{copy.investigation.sidebar.stats.people}</dt>
                <dd>{counts.people.toLocaleString('es-ES')}</dd>
              </div>
              <div>
                <dt>{copy.investigation.sidebar.stats.organisms}</dt>
                <dd>{counts.public_organisms.toLocaleString('es-ES')}</dd>
              </div>
              <div>
                <dt>{copy.investigation.sidebar.stats.weakLinks}</dt>
                <dd>{counts.entity_links_weak.toLocaleString('es-ES')}</dd>
              </div>
              <div>
                <dt>{copy.investigation.sidebar.stats.webSources}</dt>
                <dd>{counts.web_sources.toLocaleString('es-ES')}</dd>
              </div>
            </dl>
            <div className="inv-timestamps">
              <span>
                {copy.investigation.sidebar.lastRun}: {formatDateTime(summary.last_agent_run?.started_at)}
              </span>
              <span>
                {copy.investigation.sidebar.lastIngestion}: {formatDateTime(summary.last_ingestion_at)}
              </span>
            </div>
          </>
        )}
      </div>
    </div>
  )
}
