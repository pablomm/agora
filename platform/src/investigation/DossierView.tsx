import { useEffect, useState } from 'react'
import { copy } from '../app/copy'
import { investigationApi } from '../data/api'
import {
  alertDetailHref,
  entityDossierHref,
  formatDateShort,
  formatEuros,
  investigationHref,
  parseJsonSafe,
  weakLinksHref,
} from './routes'
import type { ContractDetail, EntityDossier, EntityLinkItem } from './types'

interface Props {
  kind: string
  id: string
}

export function DossierView({ kind, id }: Props) {
  const requestKey = `${kind}|${id}`
  const [dossierState, setDossierState] = useState<{
    key: string
    data?: EntityDossier
    failed?: boolean
  }>()
  const [contractState, setContractState] = useState<{ key: string; data?: ContractDetail }>()

  useEffect(() => {
    let cancelled = false

    investigationApi
      .entityDossier(kind, id)
      .then((res) => {
        if (!cancelled) setDossierState({ key: requestKey, data: res })
      })
      .catch(() => {
        if (!cancelled) setDossierState({ key: requestKey, failed: true })
      })

    if (kind === 'contract') {
      investigationApi
        .contractDetail(id)
        .then((cd) => {
          if (!cancelled) setContractState({ key: requestKey, data: cd })
        })
        .catch(() => {})
    }

    return () => {
      cancelled = true
    }
  }, [kind, id, requestKey])

  const loading = dossierState?.key !== requestKey
  const failed = Boolean(dossierState?.key === requestKey && dossierState.failed)
  const dossier = dossierState?.key === requestKey ? dossierState.data : undefined
  const contractDetail = contractState?.key === requestKey ? contractState.data : undefined

  if (loading) {
    return (
      <div className="inv-view">
        <nav className="dataset-breadcrumb">
          <a href={investigationHref('explorer')}>{`← ${copy.investigation.dossier.back}`}</a>
        </nav>
        <p className="inv-muted-msg">{copy.investigation.loading}</p>
      </div>
    )
  }

  if (failed || !dossier) {
    return (
      <div className="inv-view">
        <nav className="dataset-breadcrumb">
          <a href={investigationHref('explorer')}>{`← ${copy.investigation.dossier.back}`}</a>
        </nav>
        <div className="inv-empty-card">
          <p>{copy.investigation.dossier.notFound}</p>
        </div>
      </div>
    )
  }

  const ent = dossier.entity ?? {}
  const title = String(
    ent.name ?? ent.full_name ?? ent.title ?? ent.expediente ?? ent.borme_persona_hash ?? dossier.id,
  )

  return (
    <div className="inv-view">
      <nav className="dataset-breadcrumb">
        <a href={investigationHref('explorer')}>{`← ${copy.investigation.dossier.back}`}</a>
      </nav>

      <header className="inv-detail-header">
        <div className="inv-detail-badges">
          <span className="inv-hit-kind">{copy.investigation.entityKinds[dossier.kind] ?? dossier.kind}</span>
          {ent.nif !== undefined && ent.nif !== null && <span className="chip">NIF {String(ent.nif)}</span>}
          {ent.dir3_code !== undefined && ent.dir3_code !== null && (
            <span className="chip">DIR3 {String(ent.dir3_code)}</span>
          )}
          {ent.status !== undefined && ent.status !== null && <span className="chip">{String(ent.status)}</span>}
          {dossier.kind === 'person' && (
            <span className={`chip ${ent.is_deanonymized ? 'is-open' : 'is-restricted'}`}>
              {ent.is_deanonymized
                ? `${copy.investigation.dossier.deanonymized} (${String(ent.deanonymized_method ?? 'nativo')})`
                : copy.investigation.dossier.unresolvedHash}
            </span>
          )}
          {Boolean(ent.homonym_risk) && (
            <span className="inv-badge is-sev-medium">{copy.investigation.dossier.homonymRisk}</span>
          )}
        </div>

        <h1>{title}</h1>

        <div className="inv-detail-meta">
          <code>{dossier.id}</code>
          {ent.domicilio !== undefined && ent.domicilio !== null && <span>{String(ent.domicilio)}</span>}
          {ent.capital_euros !== undefined && ent.capital_euros !== null && (
            <span>Capital: {formatEuros(Number(ent.capital_euros))}</span>
          )}
          {ent.constitution_date !== undefined && ent.constitution_date !== null && (
            <span>Constitución: {formatDateShort(String(ent.constitution_date))}</span>
          )}
          {ent.award_amount !== undefined && ent.award_amount !== null && (
            <span>Adjudicación: {formatEuros(Number(ent.award_amount))}</span>
          )}
          {ent.amount !== undefined && ent.amount !== null && (
            <span>Importe: {formatEuros(Number(ent.amount))}</span>
          )}
        </div>

        <div className="inv-detail-actions">
          <a href={weakLinksHref(dossier.kind, dossier.id, 2)} className="inv-primary-btn">
            {copy.investigation.dossier.openGraph}
          </a>
          {typeof ent.territory_id === 'string' && ent.territory_id !== dossier.id && (
            <a href={entityDossierHref('territory', ent.territory_id)} className="inv-secondary-btn">
              Territorio: {ent.territory_id}
            </a>
          )}
        </div>
      </header>

      {dossier.aliases.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.aliases} ({dossier.aliases.length})
          </h2>
          <ul className="dataset-keywords">
            {dossier.aliases.map((al) => (
              <li key={al.id}>
                {al.alias_name}
                {al.identifier_value ? ` (${al.identifier_type}: ${al.identifier_value})` : ''}
              </li>
            ))}
          </ul>
        </section>
      )}

      <div className="inv-detail-grid">
        <section className="inv-card inv-links-card is-direct">
          <h2>
            {copy.investigation.dossier.directLinks} ({dossier.direct_links.length})
          </h2>
          {dossier.direct_links.length === 0 ? (
            <p className="inv-muted-msg">{copy.investigation.dossier.noDirectLinks}</p>
          ) : (
            <LinkList links={dossier.direct_links} selfKind={dossier.kind} selfId={dossier.id} />
          )}
        </section>

        <section className="inv-card inv-links-card is-weak">
          <h2>
            {copy.investigation.dossier.weakLinks} ({dossier.inferred_weak_links.length})
          </h2>
          {dossier.inferred_weak_links.length === 0 ? (
            <p className="inv-muted-msg">{copy.investigation.dossier.noWeakLinks}</p>
          ) : (
            <LinkList links={dossier.inferred_weak_links} selfKind={dossier.kind} selfId={dossier.id} />
          )}
        </section>
      </div>

      {contractDetail && (
        <section className="inv-card">
          <h2>
            {copy.investigation.explorer.pliegosHeading} ({contractDetail.documents.length})
          </h2>
          {contractDetail.documents.length === 0 ? (
            <p className="inv-muted-msg">{copy.investigation.explorer.noPliegos}</p>
          ) : (
            <ul className="inv-evidence-list">
              {contractDetail.documents.map((doc) => (
                <li key={doc.id} className="inv-evidence-item">
                  <div className="inv-evidence-top">
                    <span className="inv-hit-kind">{doc.doc_type}</span>
                    {doc.mime_type && <span className="chip">{doc.mime_type}</span>}
                  </div>
                  <strong>{doc.title}</strong>
                  {doc.extracted_text_summary && <p className="inv-prose">{doc.extracted_text_summary}</p>}
                  {doc.document_url && (
                    <a
                      href={doc.document_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-button"
                    >
                      {copy.investigation.explorer.documentUrl} ↗
                    </a>
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      {dossier.alerts.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.alerts} ({dossier.alerts.length})
          </h2>
          <ul className="inv-evidence-list">
            {dossier.alerts.map((al) => (
              <li key={al.id} className="inv-evidence-item">
                <div className="inv-evidence-top">
                  <span className={`inv-badge is-sev-${al.severity}`}>
                    {copy.investigation.severities[al.severity] ?? al.severity}
                  </span>
                  <span className={`inv-badge is-status-${al.status}`}>
                    {copy.investigation.statuses[al.status] ?? al.status}
                  </span>
                </div>
                <a href={alertDetailHref(al.id)} className="inv-row-link">
                  {al.title}
                </a>
                <p className="inv-cell-excerpt">{al.summary}</p>
              </li>
            ))}
          </ul>
        </section>
      )}

      {dossier.contracts.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.contracts} ({dossier.contracts.length})
          </h2>
          <div className="inv-table-wrap">
            <table className="inv-table">
              <thead>
                <tr>
                  <th>{copy.investigation.explorer.columns.contract}</th>
                  <th>{copy.investigation.explorer.columns.procedure}</th>
                  <th className="is-number">{copy.investigation.explorer.columns.amount}</th>
                  <th>{copy.investigation.explorer.columns.date}</th>
                </tr>
              </thead>
              <tbody>
                {dossier.contracts.map((c) => (
                  <tr key={c.id}>
                    <td>
                      <a href={entityDossierHref('contract', c.id)} className="inv-row-link">
                        {c.title}
                      </a>
                      <span className="inv-cell-sub">{c.expediente || c.external_id}</span>
                    </td>
                    <td>{c.is_minor_contract ? 'Menor' : c.procedure_type || c.contract_type || '—'}</td>
                    <td className="is-number">{formatEuros(c.award_amount ?? c.estimated_value)}</td>
                    <td>{formatDateShort(c.awarded_at ?? c.published_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {dossier.subsidies.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.subsidies} ({dossier.subsidies.length})
          </h2>
          <div className="inv-table-wrap">
            <table className="inv-table">
              <thead>
                <tr>
                  <th>{copy.investigation.explorer.columns.subsidyTitle}</th>
                  <th>{copy.investigation.explorer.columns.beneficiary}</th>
                  <th className="is-number">{copy.investigation.explorer.columns.amount}</th>
                  <th>{copy.investigation.explorer.columns.date}</th>
                </tr>
              </thead>
              <tbody>
                {dossier.subsidies.map((s) => (
                  <tr key={s.id}>
                    <td>
                      <a href={entityDossierHref('subsidy', s.id)} className="inv-row-link">
                        {s.title}
                      </a>
                    </td>
                    <td>{s.beneficiary_name_raw || s.beneficiary_company_name || 'Enmascarado'}</td>
                    <td className="is-number">{formatEuros(s.amount)}</td>
                    <td>{formatDateShort(s.granted_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {dossier.company_roles.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.companyRoles} ({dossier.company_roles.length})
          </h2>
          <ul className="inv-evidence-list">
            {dossier.company_roles.map((r) => (
              <li key={r.id} className="inv-evidence-item">
                <div className="inv-evidence-top">
                  <span className="inv-hit-kind">{r.action_type}</span>
                  <span className="chip">{r.role}</span>
                  <span>{formatDateShort(r.borme_date)}</span>
                </div>
                <div className="inv-evidence-links">
                  <a href={entityDossierHref('company', r.company_id)} className="inv-entity-link">
                    {r.company_name || r.company_id}
                  </a>
                  <span>·</span>
                  <a href={entityDossierHref('person', r.person_id)} className="inv-entity-link">
                    {r.person_name || r.full_name || r.person_id}
                  </a>
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}

      {dossier.electoral_candidacies.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.electoral} ({dossier.electoral_candidacies.length})
          </h2>
          <ul className="inv-evidence-list">
            {dossier.electoral_candidacies.map((el) => (
              <li key={el.id} className="inv-evidence-item">
                <div className="inv-evidence-top">
                  <span className="inv-hit-kind">{el.election_type}</span>
                  <span className="chip">{el.year}</span>
                  {el.position_order !== null && <span className="chip">Puesto #{el.position_order}</span>}
                </div>
                <strong>
                  <a href={entityDossierHref('person', el.person_id)} className="inv-entity-link">
                    {el.candidate_name_raw}
                  </a>{' '}
                  — {el.party_name}
                </strong>
                {el.constituency_name && <span className="inv-cell-sub">{el.constituency_name}</span>}
              </li>
            ))}
          </ul>
        </section>
      )}

      {dossier.public_officials.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.officials} ({dossier.public_officials.length})
          </h2>
          <ul className="inv-evidence-list">
            {dossier.public_officials.map((off) => (
              <li key={off.id} className="inv-evidence-item">
                <div className="inv-evidence-top">
                  <span className="inv-hit-kind">{off.role_category}</span>
                  <span className="chip">{off.is_active ? 'Activo' : 'Cesado'}</span>
                  {off.annual_remuneration !== null && (
                    <span className="chip">{formatEuros(off.annual_remuneration)}/año</span>
                  )}
                </div>
                <strong>
                  <a href={entityDossierHref('person', off.person_id)} className="inv-entity-link">
                    {off.full_name_raw}
                  </a>{' '}
                  — {off.role_title}
                </strong>
                {off.post_cessation_activity && (
                  <span className="inv-cell-sub">Actividad post-cese: {off.post_cessation_activity}</span>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}

      {dossier.boe_events.length > 0 && (
        <section className="inv-card">
          <h2>
            {copy.investigation.dossier.boeEvents} ({dossier.boe_events.length})
          </h2>
          <ul className="inv-evidence-list">
            {dossier.boe_events.map((ev) => (
              <li key={ev.id} className="inv-evidence-item">
                <div className="inv-evidence-top">
                  <span className="inv-hit-kind">{ev.gazette}</span>
                  <span className="chip">{ev.event_type}</span>
                  <span>{formatDateShort(ev.published_at)}</span>
                </div>
                <a href={entityDossierHref('boe_event', ev.id)} className="inv-row-link">
                  {ev.title}
                </a>
                {ev.summary_text && <p className="inv-cell-excerpt">{ev.summary_text}</p>}
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}

function LinkList({
  links,
  selfKind,
  selfId,
}: {
  links: EntityLinkItem[]
  selfKind: string
  selfId: string
}) {
  return (
    <ul className="inv-evidence-list">
      {links.map((link) => {
        const isSrc = link.src_type === selfKind && link.src_id === selfId
        const otherType = link.peer_type ?? (isSrc ? link.dst_type : link.src_type)
        const otherId = link.peer_id ?? (isSrc ? link.dst_id : link.src_id)
        const otherLabel = link.peer_label || (isSrc ? link.dst_label : link.src_label) || otherId
        const evidence =
          link.evidence && typeof link.evidence === 'object'
            ? link.evidence
            : parseJsonSafe<Record<string, unknown>>(link.evidence_json, {})
        const evEntries = Object.entries(evidence).slice(0, 4)

        return (
          <li key={link.id} className={`inv-evidence-item inv-link-item is-${link.link_kind}`}>
            <div className="inv-evidence-top">
              <span className="inv-hit-kind">{link.relation_code}</span>
              <span className="chip">
                {copy.investigation.dossier.confidence}: {Math.round(link.confidence * 100)} %
              </span>
              <span className="chip">{copy.investigation.dossier.hops(link.hop_count)}</span>
            </div>
            <a href={entityDossierHref(otherType, otherId)} className="inv-row-link">
              {otherLabel || otherId}
            </a>
            <span className="inv-cell-sub">
              {copy.investigation.entityKinds[otherType] ?? otherType} · <code>{otherId}</code>
            </span>
            {evEntries.length > 0 && (
              <div className="inv-evidence-meta">
                {evEntries.map(([k, v]) => (
                  <span key={k}>
                    {k}: {typeof v === 'object' ? JSON.stringify(v) : String(v)}
                  </span>
                ))}
              </div>
            )}
          </li>
        )
      })}
    </ul>
  )
}
