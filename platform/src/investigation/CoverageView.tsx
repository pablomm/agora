import { useEffect, useState } from 'react'
import { copy } from '../app/copy'
import { investigationApi } from '../data/api'
import { ccaaName, entityDossierHref, formatDateTime } from './routes'
import type { AgentRunRecord, CoverageResponse, ScheduledJob } from './types'

interface Props {
  refreshToken: number
  onSummaryRefresh: () => void
}

export function CoverageView({ refreshToken, onSummaryRefresh }: Props) {
  const [reloadNonce, setReloadNonce] = useState(0)
  const requestKey = `${refreshToken}|${reloadNonce}`
  const [state, setState] = useState<{
    key: string
    coverage?: CoverageResponse
    schedules: ScheduledJob[]
    agentRuns: AgentRunRecord[]
    failed?: boolean
  }>()

  const [busyScheduleId, setBusyScheduleId] = useState<string>()
  const [intervalDrafts, setIntervalDrafts] = useState<Record<string, string>>({})
  const [newName, setNewName] = useState('')
  const [newType, setNewType] = useState<'agent_sweep' | 'ingest_and_link' | 'investigate_pending_alerts'>(
    'agent_sweep',
  )
  const [newInterval, setNewInterval] = useState('360')
  const [creatingSchedule, setCreatingSchedule] = useState(false)
  const [scheduleError, setScheduleError] = useState<string>()

  useEffect(() => {
    let cancelled = false
    Promise.all([
      investigationApi.coverage(),
      investigationApi.schedules(),
      investigationApi.runs(15),
    ])
      .then(([cov, sched, runs]) => {
        if (cancelled) return
        const drafts: Record<string, string> = {}
        for (const j of sched.items) drafts[j.id] = String(j.interval_minutes)
        setIntervalDrafts(drafts)
        setState({
          key: requestKey,
          coverage: cov,
          schedules: sched.items,
          agentRuns: runs.items,
        })
      })
      .catch(() => {
        if (!cancelled) {
          setState({
            key: requestKey,
            schedules: [],
            agentRuns: [],
            failed: true,
          })
        }
      })
    return () => {
      cancelled = true
    }
  }, [requestKey])

  const loading = state?.key !== requestKey
  const failed = Boolean(state?.key === requestKey && state.failed)
  const coverage = state?.key === requestKey ? state.coverage : undefined
  const schedules = state?.key === requestKey ? state.schedules : []
  const agentRuns = state?.key === requestKey ? state.agentRuns : []

  const handleToggleSchedule = async (job: ScheduledJob) => {
    setBusyScheduleId(job.id)
    setScheduleError(undefined)
    try {
      const updated = await investigationApi.updateSchedule(job.id, { enabled: !job.enabled })
      setState((prev) =>
        prev && prev.key === requestKey
          ? { ...prev, schedules: prev.schedules.map((j) => (j.id === job.id ? updated : j)) }
          : prev,
      )
    } catch (err) {
      setScheduleError(
        err instanceof Error
          ? `${copy.investigation.coverage.scheduleError} (${err.message})`
          : copy.investigation.coverage.scheduleError,
      )
    } finally {
      setBusyScheduleId(undefined)
    }
  }

  const handleSaveInterval = async (job: ScheduledJob) => {
    const mins = Number(intervalDrafts[job.id])
    if (!Number.isFinite(mins) || mins < 1) return
    setBusyScheduleId(job.id)
    setScheduleError(undefined)
    try {
      const updated = await investigationApi.updateSchedule(job.id, { interval_minutes: Math.round(mins) })
      setState((prev) =>
        prev && prev.key === requestKey
          ? { ...prev, schedules: prev.schedules.map((j) => (j.id === job.id ? updated : j)) }
          : prev,
      )
    } catch (err) {
      setScheduleError(
        err instanceof Error
          ? `${copy.investigation.coverage.scheduleError} (${err.message})`
          : copy.investigation.coverage.scheduleError,
      )
    } finally {
      setBusyScheduleId(undefined)
    }
  }

  const handleRunNow = async (job: ScheduledJob) => {
    setBusyScheduleId(job.id)
    setScheduleError(undefined)
    try {
      await investigationApi.updateSchedule(job.id, { run_now: true })
      setReloadNonce((n) => n + 1)
      onSummaryRefresh()
    } catch (err) {
      setScheduleError(
        err instanceof Error
          ? `${copy.investigation.coverage.scheduleError} (${err.message})`
          : copy.investigation.coverage.scheduleError,
      )
    } finally {
      setBusyScheduleId(undefined)
    }
  }

  const handleCreateSchedule = async (event: React.FormEvent) => {
    event.preventDefault()
    const name = newName.trim()
    const mins = Number(newInterval)
    if (!name || !Number.isFinite(mins) || mins < 1 || creatingSchedule) return
    setCreatingSchedule(true)
    setScheduleError(undefined)
    try {
      const created = await investigationApi.createSchedule({
        name,
        job_type: newType,
        interval_minutes: Math.round(mins),
        enabled: true,
      })
      setState((prev) =>
        prev && prev.key === requestKey
          ? { ...prev, schedules: [...prev.schedules, created] }
          : prev,
      )
      setIntervalDrafts((prev) => ({ ...prev, [created.id]: String(created.interval_minutes) }))
      setNewName('')
    } catch (err) {
      setScheduleError(
        err instanceof Error
          ? `${copy.investigation.coverage.scheduleError} (${err.message})`
          : copy.investigation.coverage.scheduleError,
      )
    } finally {
      setCreatingSchedule(false)
    }
  }

  if (loading) {
    return (
      <div className="inv-view">
        <header className="inv-header">
          <div>
            <h1>{copy.investigation.coverage.title}</h1>
            <p>{copy.investigation.coverage.subtitle}</p>
          </div>
        </header>
        <p className="inv-muted-msg">{copy.investigation.loading}</p>
      </div>
    )
  }

  if (failed || !coverage) {
    return (
      <div className="inv-view">
        <header className="inv-header">
          <div>
            <h1>{copy.investigation.coverage.title}</h1>
            <p>{copy.investigation.coverage.subtitle}</p>
          </div>
        </header>
        <div className="inv-empty-card">
          <p>{copy.investigation.unavailableApi}</p>
          <button type="button" className="inv-secondary-btn" onClick={() => setReloadNonce((n) => n + 1)}>
            {copy.investigation.retry}
          </button>
        </div>
      </div>
    )
  }

  return (
    <div className="inv-view">
      <header className="inv-header">
        <div>
          <h1>{copy.investigation.coverage.title}</h1>
          <p>{copy.investigation.coverage.subtitle}</p>
        </div>
      </header>

      <section className="inv-card">
        <h2>{copy.investigation.coverage.schedulesHeading}</h2>
        {schedules.length === 0 ? (
          <p className="inv-muted-msg">{copy.investigation.coverage.noSchedules}</p>
        ) : (
          <div className="inv-table-wrap">
            <table className="inv-table">
              <thead>
                <tr>
                  <th>Tarea</th>
                  <th>Tipo</th>
                  <th>{copy.investigation.coverage.intervalMinutes}</th>
                  <th>Estado</th>
                  <th>Última ejecución</th>
                  <th>Acciones</th>
                </tr>
              </thead>
              <tbody>
                {schedules.map((job) => {
                  const busy = busyScheduleId === job.id
                  return (
                    <tr key={job.id}>
                      <td>
                        <strong>{job.name}</strong>
                        <span className="inv-cell-sub">{job.id}</span>
                      </td>
                      <td>
                        <span className="chip">
                          {copy.investigation.coverage.jobTypes[job.job_type] ?? job.job_type}
                        </span>
                      </td>
                      <td>
                        <div className="inv-interval-edit">
                          <input
                            type="number"
                            min={1}
                            value={intervalDrafts[job.id] ?? String(job.interval_minutes)}
                            onChange={(e) =>
                              setIntervalDrafts((prev) => ({ ...prev, [job.id]: e.target.value }))
                            }
                            aria-label={`${copy.investigation.coverage.intervalMinutes}: ${job.name}`}
                          />
                          <button
                            type="button"
                            className="inv-btn-sm"
                            disabled={busy}
                            onClick={() => handleSaveInterval(job)}
                          >
                            {copy.investigation.coverage.saveInterval}
                          </button>
                        </div>
                      </td>
                      <td>
                        <button
                          type="button"
                          className={`inv-badge ${job.enabled ? 'is-status-confirmed' : 'is-status-dismissed'}`}
                          disabled={busy}
                          onClick={() => handleToggleSchedule(job)}
                        >
                          {job.enabled
                            ? copy.investigation.coverage.enabled
                            : copy.investigation.coverage.paused}
                        </button>
                      </td>
                      <td>
                        <span>{formatDateTime(job.last_run_at)}</span>
                        {job.last_status && <span className="inv-cell-sub">{job.last_status}</span>}
                      </td>
                      <td>
                        <button
                          type="button"
                          className="inv-btn-sm"
                          disabled={busy}
                          onClick={() => handleRunNow(job)}
                        >
                          {copy.investigation.coverage.runScheduleNow}
                        </button>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}

        <form className="inv-schedule-form" onSubmit={handleCreateSchedule}>
          <input
            type="text"
            placeholder={copy.investigation.coverage.scheduleNamePlaceholder}
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            required
          />
          <select
            value={newType}
            onChange={(e) =>
              setNewType(
                e.target.value as 'agent_sweep' | 'ingest_and_link' | 'investigate_pending_alerts',
              )
            }
          >
            {Object.entries(copy.investigation.coverage.jobTypes).map(([id, label]) => (
              <option key={id} value={id}>
                {label}
              </option>
            ))}
          </select>
          <input
            type="number"
            min={1}
            value={newInterval}
            onChange={(e) => setNewInterval(e.target.value)}
            aria-label={copy.investigation.coverage.intervalMinutes}
          />
          <button type="submit" className="inv-secondary-btn" disabled={creatingSchedule}>
            {copy.investigation.coverage.createSchedule}
          </button>
        </form>
        {scheduleError && <p className="inv-notice is-error">{scheduleError}</p>}
      </section>

      <section className="inv-card">
        <h2>{copy.investigation.coverage.matrixHeading}</h2>
        <div className="inv-table-wrap">
          <table className="inv-table">
            <thead>
              <tr>
                <th>Territorio / CC. AA.</th>
                <th className="is-number">Organismos</th>
                <th className="is-number">Contratos</th>
                <th className="is-number">Subvenciones</th>
                <th>Estado</th>
              </tr>
            </thead>
            <tbody>
              {coverage.territorial_coverage.map((row) => {
                const terrId =
                  row.territory_id ??
                  (row.ccaa_code ? `es:ine:ccaa:${row.ccaa_code}` : 'es:country:es')
                const covState = row.status ?? 'configured'
                return (
                  <tr key={row.ccaa_code ?? 'state'}>
                    <td>
                      <a href={entityDossierHref('territory', terrId)} className="inv-row-link">
                        {row.ccaa_name || ccaaName(row.ccaa_code)}
                      </a>
                      {row.ccaa_code && <span className="inv-cell-sub">INE {row.ccaa_code}</span>}
                    </td>
                    <td className="is-number">{(row.organisms_count ?? 0).toLocaleString('es-ES')}</td>
                    <td className="is-number">{(row.procurement_count ?? 0).toLocaleString('es-ES')}</td>
                    <td className="is-number">{(row.subsidies_count ?? 0).toLocaleString('es-ES')}</td>
                    <td>
                      <span className={`chip ${covState.includes('full') ? 'is-open' : ''}`}>
                        {copy.investigation.coverage.coverageStatuses[covState] ?? covState}
                      </span>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </section>

      <section className="inv-card">
        <h2>
          {copy.investigation.coverage.sourcesHeading} ({coverage.sources.length})
        </h2>
        <div className="inv-table-wrap">
          <table className="inv-table">
            <thead>
              <tr>
                <th>Fuente</th>
                <th>Dominio / Ámbito</th>
                <th>Cobertura</th>
                <th>Última sincronización</th>
              </tr>
            </thead>
            <tbody>
              {coverage.sources.map((src) => (
                <tr key={src.id}>
                  <td>
                    <div className="inv-cell-main">
                      {src.portal_url ? (
                        <a
                          href={src.portal_url}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="inv-row-link"
                        >
                          {src.name} ↗
                        </a>
                      ) : (
                        <strong>{src.name}</strong>
                      )}
                      {src.coverage_notes && <span className="inv-cell-sub">{src.coverage_notes}</span>}
                    </div>
                  </td>
                  <td>
                    <span className="chip">{src.domain}</span>{' '}
                    <span className="chip">{ccaaName(src.ccaa_code)}</span>
                  </td>
                  <td>
                    <span className={`chip ${src.coverage_status.includes('full') ? 'is-open' : ''}`}>
                      {copy.investigation.coverage.coverageStatuses[src.coverage_status] ?? src.coverage_status}
                    </span>
                  </td>
                  <td>{formatDateTime(src.last_synced_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <div className="inv-detail-grid">
        <section className="inv-card">
          <h2>{copy.investigation.coverage.runsHeading}</h2>
          {coverage.recent_runs.length === 0 ? (
            <p className="inv-muted-msg">{copy.investigation.coverage.noRuns}</p>
          ) : (
            <ul className="inv-evidence-list">
              {coverage.recent_runs.map((run) => (
                <li key={run.id} className="inv-evidence-item">
                  <div className="inv-evidence-top">
                    <span className="inv-hit-kind">{run.pipeline_name}</span>
                    <span
                      className={`inv-badge ${run.status === 'success' ? 'is-status-confirmed' : run.status === 'failed' ? 'is-sev-critical' : 'is-status-new'}`}
                    >
                      {run.status}
                    </span>
                    <span>{formatDateTime(run.extracted_at)}</span>
                  </div>
                  <strong>{run.source_id}</strong>
                  <div className="inv-evidence-meta">
                    <span>Leídos: {run.records_read.toLocaleString('es-ES')}</span>
                    <span>Insertados/Act.: {run.records_upserted.toLocaleString('es-ES')}</span>
                    {run.raw_sha256 && <code>SHA-256: {run.raw_sha256.slice(0, 14)}…</code>}
                  </div>
                  {run.error_message && <p className="inv-notice is-error">{run.error_message}</p>}
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="inv-card">
          <h2>{copy.investigation.coverage.agentRunsHeading}</h2>
          {agentRuns.length === 0 ? (
            <p className="inv-muted-msg">{copy.investigation.coverage.noAgentRuns}</p>
          ) : (
            <ul className="inv-evidence-list">
              {agentRuns.map((ar) => (
                <li key={ar.id} className="inv-evidence-item">
                  <div className="inv-evidence-top">
                    <span className="inv-hit-kind">{ar.trigger}</span>
                    <span
                      className={`inv-badge ${ar.status === 'success' ? 'is-status-confirmed' : ar.status === 'failed' ? 'is-sev-critical' : 'is-status-new'}`}
                    >
                      {ar.status}
                    </span>
                    <span>{formatDateTime(ar.started_at)}</span>
                  </div>
                  <strong>{ar.prompt || 'Barrido general automático'}</strong>
                  <div className="inv-evidence-meta">
                    <span>
                      Scripts: {ar.scripts_succeeded}/{ar.scripts_generated}
                    </span>
                    <span>Alertas emitidas: {ar.alerts_emitted}</span>
                  </div>
                  {ar.error_message && <p className="inv-notice is-error">{ar.error_message}</p>}
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  )
}
