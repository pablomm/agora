import { useEffect, useState } from 'react'
import { copy } from '../app/copy'
import { investigationApi } from '../data/api'
import { alertDetailHref, formatDateTime } from './routes'
import type { AlertItem, AlertSeverity, AlertStatus } from './types'

interface Props {
  refreshToken: number
  onSummaryRefresh: () => void
}

const PAGE_SIZE = 25
const SEVERITIES: AlertSeverity[] = ['critical', 'high', 'medium', 'low']
const STATUSES: AlertStatus[] = ['new', 'investigated', 'confirmed', 'dismissed']

export function AlertsView({ refreshToken, onSummaryRefresh }: Props) {
  const [severity, setSeverity] = useState('')
  const [status, setStatus] = useState('')
  const [patternType, setPatternType] = useState('')
  const [offset, setOffset] = useState(0)
  const [reloadNonce, setReloadNonce] = useState(0)

  const requestKey = `${severity}|${status}|${patternType}|${offset}|${refreshToken}|${reloadNonce}`
  const [state, setState] = useState<{
    key: string
    items: AlertItem[]
    total: number
    failed?: boolean
  }>()
  const [updatingId, setUpdatingId] = useState<string>()
  const [actionError, setActionError] = useState<string>()

  useEffect(() => {
    let cancelled = false
    investigationApi
      .alerts({
        severity: severity || undefined,
        status: status || undefined,
        pattern_type: patternType || undefined,
        limit: PAGE_SIZE,
        offset,
      })
      .then((res) => {
        if (!cancelled) setState({ key: requestKey, items: res.items, total: res.total })
      })
      .catch(() => {
        if (!cancelled) setState({ key: requestKey, items: [], total: 0, failed: true })
      })
    return () => {
      cancelled = true
    }
  }, [requestKey, severity, status, patternType, offset])

  const loading = state?.key !== requestKey
  const failed = Boolean(state?.key === requestKey && state.failed)
  const items = state?.key === requestKey ? state.items : []
  const total = state?.key === requestKey ? state.total : 0

  const handleStatus = async (alertId: string, nextStatus: AlertStatus) => {
    setUpdatingId(alertId)
    setActionError(undefined)
    try {
      const updated = await investigationApi.updateAlertStatus(alertId, nextStatus)
      setState((prev) =>
        prev && prev.key === requestKey
          ? {
              ...prev,
              items: prev.items.map((a) =>
                a.id === alertId ? { ...a, status: updated.status ?? nextStatus } : a,
              ),
            }
          : prev,
      )
      onSummaryRefresh()
    } catch (err) {
      setActionError(
        err instanceof Error
          ? `${copy.investigation.alerts.updateError} (${err.message})`
          : copy.investigation.alerts.updateError,
      )
    } finally {
      setUpdatingId(undefined)
    }
  }

  const hasFilters = Boolean(severity || status || patternType)

  return (
    <div className="inv-view">
      <header className="inv-header">
        <div>
          <h1>{copy.investigation.alerts.title}</h1>
          <p>{copy.investigation.alerts.subtitle}</p>
        </div>
        <span className="inv-total-pill">{copy.investigation.alerts.totalCount(total)}</span>
      </header>

      <div className="inv-filter-bar">
        <label className="inv-filter-field">
          <span>{copy.investigation.alerts.severityFilter}</span>
          <select
            value={severity}
            onChange={(e) => {
              setSeverity(e.target.value)
              setOffset(0)
            }}
          >
            <option value="">{copy.investigation.alerts.allSeverities}</option>
            {SEVERITIES.map((s) => (
              <option key={s} value={s}>
                {copy.investigation.severities[s]}
              </option>
            ))}
          </select>
        </label>

        <label className="inv-filter-field">
          <span>{copy.investigation.alerts.statusFilter}</span>
          <select
            value={status}
            onChange={(e) => {
              setStatus(e.target.value)
              setOffset(0)
            }}
          >
            <option value="">{copy.investigation.alerts.allStatuses}</option>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {copy.investigation.statuses[s]}
              </option>
            ))}
          </select>
        </label>

        <label className="inv-filter-field">
          <span>{copy.investigation.alerts.patternFilter}</span>
          <select
            value={patternType}
            onChange={(e) => {
              setPatternType(e.target.value)
              setOffset(0)
            }}
          >
            <option value="">{copy.investigation.alerts.allPatterns}</option>
            {Object.entries(copy.investigation.patterns).map(([k, label]) => (
              <option key={k} value={k}>
                {label}
              </option>
            ))}
          </select>
        </label>

        {hasFilters && (
          <button
            type="button"
            className="text-button"
            onClick={() => {
              setSeverity('')
              setStatus('')
              setPatternType('')
              setOffset(0)
            }}
          >
            {copy.investigation.alerts.clearFilters}
          </button>
        )}
      </div>

      {actionError && <p className="inv-notice is-error">{actionError}</p>}

      {failed ? (
        <div className="inv-empty-card">
          <p>{copy.investigation.unavailableApi}</p>
          <button type="button" className="inv-secondary-btn" onClick={() => setReloadNonce((n) => n + 1)}>
            {copy.investigation.retry}
          </button>
        </div>
      ) : loading ? (
        <p className="inv-muted-msg">{copy.investigation.loading}</p>
      ) : items.length === 0 ? (
        <div className="inv-empty-card">
          <p>{copy.investigation.alerts.empty}</p>
        </div>
      ) : (
        <>
          <div className="inv-table-wrap">
            <table className="inv-table">
              <thead>
                <tr>
                  <th>{copy.investigation.alerts.columns.title}</th>
                  <th>{copy.investigation.alerts.columns.severity}</th>
                  <th>{copy.investigation.alerts.columns.status}</th>
                  <th className="is-number">{copy.investigation.alerts.columns.confidence}</th>
                  <th className="is-number">{copy.investigation.alerts.columns.evidence}</th>
                  <th className="is-number">{copy.investigation.alerts.columns.web}</th>
                  <th>{copy.investigation.alerts.columns.actions}</th>
                </tr>
              </thead>
              <tbody>
                {items.map((alert) => {
                  const busy = updatingId === alert.id
                  return (
                    <tr key={alert.id}>
                      <td>
                        <div className="inv-cell-main">
                          <a href={alertDetailHref(alert.id)} className="inv-row-link">
                            {alert.title}
                          </a>
                          <span className="inv-cell-sub">
                            {copy.investigation.patterns[alert.pattern_type] ?? alert.pattern_type} ·{' '}
                            {formatDateTime(alert.created_at)}
                          </span>
                          <p className="inv-cell-excerpt">{alert.summary}</p>
                        </div>
                      </td>
                      <td>
                        <span className={`inv-badge is-sev-${alert.severity}`}>
                          {copy.investigation.severities[alert.severity] ?? alert.severity}
                        </span>
                      </td>
                      <td>
                        <span className={`inv-badge is-status-${alert.status}`}>
                          {copy.investigation.statuses[alert.status] ?? alert.status}
                        </span>
                      </td>
                      <td className="is-number">{Math.round(alert.confidence * 100)} %</td>
                      <td className="is-number">{alert.evidence_count ?? '—'}</td>
                      <td className="is-number">{alert.web_sources_count ?? '—'}</td>
                      <td>
                        <div className="inv-row-actions">
                          <a href={alertDetailHref(alert.id)} className="inv-btn-sm">
                            {copy.investigation.alerts.viewDetail}
                          </a>
                          {alert.status !== 'confirmed' && (
                            <button
                              type="button"
                              className="inv-btn-sm is-confirm"
                              disabled={busy}
                              onClick={() => handleStatus(alert.id, 'confirmed')}
                            >
                              {copy.investigation.alerts.confirm}
                            </button>
                          )}
                          {alert.status !== 'dismissed' && (
                            <button
                              type="button"
                              className="inv-btn-sm is-dismiss"
                              disabled={busy}
                              onClick={() => handleStatus(alert.id, 'dismissed')}
                            >
                              {copy.investigation.alerts.dismiss}
                            </button>
                          )}
                          {alert.status === 'dismissed' && (
                            <button
                              type="button"
                              className="inv-btn-sm"
                              disabled={busy}
                              onClick={() => handleStatus(alert.id, 'new')}
                            >
                              {copy.investigation.alerts.reopen}
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>

          {total > PAGE_SIZE && (
            <div className="inv-pagination">
              <button
                type="button"
                className="inv-secondary-btn"
                disabled={offset === 0}
                onClick={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
              >
                {copy.investigation.explorer.prev}
              </button>
              <span>
                {copy.investigation.explorer.pageInfo(
                  offset + 1,
                  Math.min(offset + items.length, total),
                  total,
                )}
              </span>
              <button
                type="button"
                className="inv-secondary-btn"
                disabled={offset + PAGE_SIZE >= total}
                onClick={() => setOffset((o) => o + PAGE_SIZE)}
              >
                {copy.investigation.explorer.next}
              </button>
            </div>
          )}
        </>
      )}
    </div>
  )
}
