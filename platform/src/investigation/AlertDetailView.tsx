import { useEffect, useState } from 'react'
import { copy } from '../app/copy'
import { investigationApi } from '../data/api'
import {
  dossierKindForRecord,
  entityDossierHref,
  formatDateTime,
  formatEuros,
  investigationHref,
  parseJsonSafe,
  weakLinksHref,
} from './routes'
import type { AlertDetail, AlertStatus } from './types'

interface Props {
  alertId: string
  onSummaryRefresh: () => void
}

export function AlertDetailView({ alertId, onSummaryRefresh }: Props) {
  const [reloadNonce, setReloadNonce] = useState(0)
  const requestKey = `${alertId}|${reloadNonce}`
  const [state, setState] = useState<{ key: string; data?: AlertDetail; failed?: boolean }>()
  const [updatingStatus, setUpdatingStatus] = useState(false)
  const [statusError, setStatusError] = useState<string>()
  const [investigating, setInvestigating] = useState(false)
  const [investigateError, setInvestigateError] = useState<string>()
  const [copiedCode, setCopiedCode] = useState(false)

  useEffect(() => {
    let cancelled = false
    investigationApi
      .alertDetail(alertId)
      .then((res) => {
        if (!cancelled) setState({ key: requestKey, data: res })
      })
      .catch(() => {
        if (!cancelled) setState({ key: requestKey, failed: true })
      })
    return () => {
      cancelled = true
    }
  }, [alertId, requestKey])

  const loading = state?.key !== requestKey
  const failed = Boolean(state?.key === requestKey && state.failed)
  const detail = state?.key === requestKey ? state.data : undefined

  const handleStatus = async (next: AlertStatus) => {
    if (!detail || updatingStatus) return
    setUpdatingStatus(true)
    setStatusError(undefined)
    try {
      const updated = await investigationApi.updateAlertStatus(detail.alert.id, next)
      setState((prev) =>
        prev?.data
          ? { ...prev, data: { ...prev.data, alert: { ...prev.data.alert, status: updated.status ?? next } } }
          : prev,
      )
      onSummaryRefresh()
    } catch (err) {
      setStatusError(
        err instanceof Error
          ? `${copy.investigation.alerts.updateError} (${err.message})`
          : copy.investigation.alerts.updateError,
      )
    } finally {
      setUpdatingStatus(false)
    }
  }

  const handleReinvestigate = async () => {
    if (!detail || investigating) return
    setInvestigating(true)
    setInvestigateError(undefined)
    try {
      await investigationApi.investigateAlert(detail.alert.id)
      const fresh = await investigationApi.alertDetail(detail.alert.id)
      setState({ key: requestKey, data: fresh })
      onSummaryRefresh()
    } catch (err) {
      setInvestigateError(err instanceof Error ? err.message : copy.investigation.unavailableApi)
    } finally {
      setInvestigating(false)
    }
  }

  const handleCopyCode = (code: string) => {
    navigator.clipboard?.writeText(code).then(
      () => {
        setCopiedCode(true)
        window.setTimeout(() => setCopiedCode(false), 1800)
      },
      () => {},
    )
  }

  if (loading) {
    return (
      <div className="inv-view">
        <nav className="dataset-breadcrumb">
          <a href={investigationHref('alerts')}>{`← ${copy.investigation.alerts.backToList}`}</a>
        </nav>
        <p className="inv-muted-msg">{copy.investigation.loading}</p>
      </div>
    )
  }

  if (failed || !detail) {
    return (
      <div className="inv-view">
        <nav className="dataset-breadcrumb">
          <a href={investigationHref('alerts')}>{`← ${copy.investigation.alerts.backToList}`}</a>
        </nav>
        <div className="inv-empty-card">
          <p>{copy.investigation.unavailableApi}</p>
          <button type="button" className="inv-secondary-btn" onClick={() => setReloadNonce((n) => n + 1)}>
            {copy.investigation.retry}
          </button>
        </div>
      </div>
    )
  }

  const { alert, script, evidence_records, web_sources } = detail
  const metrics = alert.metrics ?? parseJsonSafe<Record<string, unknown>>(alert.metrics_json, {})
  const metricEntries = Object.entries(metrics)

  return (
    <div className="inv-view">
      <nav className="dataset-breadcrumb">
        <a href={investigationHref('alerts')}>{`← ${copy.investigation.alerts.backToList}`}</a>
      </nav>

      <header className="inv-detail-header">
        <div className="inv-detail-badges">
          <span className={`inv-badge is-sev-${alert.severity}`}>
            {copy.investigation.severities[alert.severity] ?? alert.severity}
          </span>
          <span className={`inv-badge is-status-${alert.status}`}>
            {copy.investigation.statuses[alert.status] ?? alert.status}
          </span>
          <span className="chip">
            {copy.investigation.patterns[alert.pattern_type] ?? alert.pattern_type}
          </span>
          <span className="chip">
            {copy.investigation.alerts.columns.confidence}: {Math.round(alert.confidence * 100)} %
          </span>
        </div>

        <h1>{alert.title}</h1>
        <p className="inv-lead">{alert.summary}</p>
        <div className="inv-detail-meta">
          <span>Emitida: {formatDateTime(alert.created_at)}</span>
          {alert.investigated_at && <span>Investigada en web: {formatDateTime(alert.investigated_at)}</span>}
          <code>{alert.id}</code>
        </div>

        <div className="inv-detail-actions">
          {alert.status !== 'confirmed' && (
            <button
              type="button"
              className="inv-primary-btn"
              disabled={updatingStatus}
              onClick={() => handleStatus('confirmed')}
            >
              {copy.investigation.alerts.confirm}
            </button>
          )}
          {alert.status !== 'dismissed' && (
            <button
              type="button"
              className="inv-secondary-btn"
              disabled={updatingStatus}
              onClick={() => handleStatus('dismissed')}
            >
              {copy.investigation.alerts.dismiss}
            </button>
          )}
          {alert.status === 'dismissed' && (
            <button
              type="button"
              className="inv-secondary-btn"
              disabled={updatingStatus}
              onClick={() => handleStatus('new')}
            >
              {copy.investigation.alerts.reopen}
            </button>
          )}
          <button
            type="button"
            className="inv-secondary-btn"
            disabled={investigating}
            onClick={handleReinvestigate}
          >
            {investigating ? copy.investigation.alerts.reinvestigating : copy.investigation.alerts.reinvestigate}
          </button>
        </div>
        {statusError && <p className="inv-notice is-error">{statusError}</p>}
        {investigateError && <p className="inv-notice is-error">{investigateError}</p>}
      </header>

      <div className="inv-detail-grid">
        <section className="inv-card">
          <h2>{copy.investigation.alerts.reasoning}</h2>
          <p className="inv-prose">{alert.reasoning}</p>

          {metricEntries.length > 0 && (
            <>
              <h3>{copy.investigation.alerts.metrics}</h3>
              <dl className="inv-kv-grid">
                {metricEntries.map(([key, value]) => (
                  <div key={key}>
                    <dt>{key}</dt>
                    <dd>{formatMetricValue(key, value)}</dd>
                  </div>
                ))}
              </dl>
            </>
          )}

          {alert.web_investigation_summary && (
            <div className="inv-web-summary">
              <h3>{copy.investigation.alerts.webSummary}</h3>
              <p>{alert.web_investigation_summary}</p>
            </div>
          )}
        </section>

        <section className="inv-card">
          <h2>
            {copy.investigation.alerts.evidenceHeading} ({evidence_records.length})
          </h2>
          {evidence_records.length === 0 ? (
            <p className="inv-muted-msg">{copy.investigation.alerts.noEvidence}</p>
          ) : (
            <ul className="inv-evidence-list">
              {evidence_records.map((ev) => {
                const snap = ev.snapshot ?? parseJsonSafe<Record<string, unknown>>(ev.snapshot_json, {})
                const kind = dossierKindForRecord(ev.record_table, ev.entity_type)
                const targetId = ev.entity_id || ev.record_id
                const label = String(
                  snap.name ?? snap.full_name ?? snap.title ?? snap.expediente ?? snap.id ?? ev.record_id,
                )
                return (
                  <li key={ev.id} className="inv-evidence-item">
                    <div className="inv-evidence-top">
                      <span className="inv-hit-kind">
                        {copy.investigation.entityKinds[kind ?? ev.record_table] ?? ev.record_table}
                      </span>
                      <span className="chip">{ev.role_in_alert}</span>
                      <code className="inv-code-muted">{ev.record_id}</code>
                    </div>
                    <strong className="inv-evidence-title">{label}</strong>
                    <div className="inv-evidence-meta">
                      {snap.nif !== undefined && <span>NIF: {String(snap.nif)}</span>}
                      {snap.dir3_code !== undefined && <span>DIR3: {String(snap.dir3_code)}</span>}
                      {snap.award_amount !== undefined && (
                        <span>Adjudicación: {formatEuros(Number(snap.award_amount))}</span>
                      )}
                      {snap.amount !== undefined && <span>Importe: {formatEuros(Number(snap.amount))}</span>}
                      {snap.capital_euros !== undefined && (
                        <span>Capital: {formatEuros(Number(snap.capital_euros))}</span>
                      )}
                      {snap.party_name !== undefined && <span>Lista: {String(snap.party_name)}</span>}
                      {snap.role_title !== undefined && <span>Cargo: {String(snap.role_title)}</span>}
                      {snap.role !== undefined && <span>Rol: {String(snap.role)}</span>}
                    </div>
                    {kind && targetId && (
                      <div className="inv-evidence-links">
                        <a href={entityDossierHref(kind, targetId)} className="text-button">
                          {copy.investigation.alerts.openDossier} →
                        </a>
                        {['organism', 'company', 'person', 'contract', 'subsidy', 'boe_event', 'territory'].includes(
                          kind,
                        ) && (
                          <a href={weakLinksHref(kind, targetId, 2)} className="text-button">
                            {copy.investigation.dossier.openGraph}
                          </a>
                        )}
                      </div>
                    )}
                  </li>
                )
              })}
            </ul>
          )}
        </section>
      </div>

      <section className="inv-card">
        <h2>
          {copy.investigation.alerts.webSourcesHeading} ({web_sources.length})
        </h2>
        {web_sources.length === 0 ? (
          <p className="inv-muted-msg">{copy.investigation.alerts.noWebSources}</p>
        ) : (
          <ul className="inv-web-list">
            {web_sources.map((src) => {
              const targetUrl = src.resolved_url || src.url
              return (
                <li key={src.id} className="inv-web-item">
                  <div className="inv-web-top">
                    <span className="inv-hit-kind">{src.source_kind}</span>
                    <span className={`inv-http-badge ${src.http_status >= 200 && src.http_status < 300 ? 'is-ok' : ''}`}>
                      HTTP {src.http_status}
                    </span>
                    <span className="chip">{src.domain}</span>
                    <span className="chip">
                      {copy.investigation.alerts.relevance}: {Math.round(src.relevance_score * 100)} %
                    </span>
                    <code className="inv-code-muted" title={src.content_sha256}>
                      SHA-256: {src.content_sha256.slice(0, 12)}…
                    </code>
                  </div>
                  <a
                    href={targetUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="inv-web-title"
                  >
                    {src.title || targetUrl} ↗
                  </a>
                  <p className="inv-web-snippet">{src.snippet}</p>
                  <div className="inv-web-meta">
                    <span>
                      {copy.investigation.alerts.queryUsed}: <em>{src.query_used}</em>
                    </span>
                    <span>
                      {copy.investigation.alerts.fetchedAt}: {formatDateTime(src.fetched_at)}
                    </span>
                  </div>
                </li>
              )
            })}
          </ul>
        )}
      </section>

      <section className="inv-card">
        <div className="inv-script-header">
          <div>
            <h2>{copy.investigation.alerts.scriptHeading}</h2>
            {script && (
              <p className="inv-script-meta">
                {copy.investigation.alerts.scriptMeta(
                  script.language,
                  script.generator,
                  Boolean(script.ast_verified),
                  script.duration_ms,
                )}
              </p>
            )}
          </div>
          {script && (
            <button
              type="button"
              className="inv-secondary-btn"
              onClick={() => handleCopyCode(script.code)}
            >
              {copiedCode ? copy.dataset.copied : copy.dataset.copy}
            </button>
          )}
        </div>
        {!script ? (
          <p className="inv-muted-msg">{copy.investigation.alerts.noScript}</p>
        ) : (
          <>
            <p className="inv-script-hypothesis">{script.hypothesis}</p>
            <div className="dataset-code">
              <pre>
                <code>{script.code.trim()}</code>
              </pre>
            </div>
            {(script.stdout_excerpt || script.stderr_excerpt) && (
              <details className="inv-script-output">
                <summary>{copy.investigation.alerts.scriptOutput}</summary>
                {script.stdout_excerpt && <pre>{script.stdout_excerpt}</pre>}
                {script.stderr_excerpt && <pre className="is-stderr">{script.stderr_excerpt}</pre>}
              </details>
            )}
          </>
        )}
      </section>
    </div>
  )
}

function formatMetricValue(key: string, value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'number') {
    if (/(amount|euros|budget|total_eur|capital|sum|remuneration)/i.test(key)) {
      return formatEuros(value)
    }
    return value.toLocaleString('es-ES', { maximumFractionDigits: 2 })
  }
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}
