import { useEffect, useState } from 'react'
import { copy } from '../app/copy'
import { investigationApi } from '../data/api'
import { Segmented } from '../sidebar/OptionControls'
import {
  ccaaName,
  entityDossierHref,
  explorerTabHref,
  formatDateShort,
  formatEuros,
  navigateHash,
  parseJsonSafe,
} from './routes'
import type {
  BoeEventItem,
  CompanyItem,
  ContractDetail,
  ContractItem,
  ElectoralCandidacyItem,
  ExplorerTab,
  InvestigationFilters,
  OrganismItem,
  PublicOfficialItem,
  SubsidyItem,
} from './types'

interface Props {
  tab?: ExplorerTab
  filters: InvestigationFilters
}

const PAGE_SIZE = 20

export function ExplorerView({ tab: routeTab, filters }: Props) {
  const [localTab, setLocalTab] = useState<ExplorerTab>('contracts')
  const activeTab = routeTab ?? localTab

  const [query, setQuery] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')

  // Tab-specific filters
  const [minorOnly, setMinorOnly] = useState(false)
  const [contractYear, setContractYear] = useState('')
  const [electoralYear, setElectoralYear] = useState('')
  const [maskedOnly, setMaskedOnly] = useState(false)
  const [companyStatus, setCompanyStatus] = useState('')
  const [activeOfficialsOnly, setActiveOfficialsOnly] = useState(false)
  const [adminLevel, setAdminLevel] = useState('')

  const filterSig = `${activeTab}|${debouncedQuery}|${filters.ccaa}|${filters.scope}|${minorOnly}|${contractYear}|${electoralYear}|${maskedOnly}|${companyStatus}|${activeOfficialsOnly}|${adminLevel}`
  const [offsetState, setOffsetState] = useState<{ sig: string; value: number; officialsValue: number }>({
    sig: filterSig,
    value: 0,
    officialsValue: 0,
  })
  const offset = offsetState.sig === filterSig ? offsetState.value : 0
  const officialsOffset = offsetState.sig === filterSig ? offsetState.officialsValue : 0
  const setOffset = (updater: (prev: number) => number) =>
    setOffsetState((prev) => ({
      sig: filterSig,
      value: updater(prev.sig === filterSig ? prev.value : 0),
      officialsValue: prev.sig === filterSig ? prev.officialsValue : 0,
    }))
  const setOfficialsOffset = (updater: (prev: number) => number) =>
    setOffsetState((prev) => ({
      sig: filterSig,
      value: prev.sig === filterSig ? prev.value : 0,
      officialsValue: updater(prev.sig === filterSig ? prev.officialsValue : 0),
    }))

  const requestKey = `${filterSig}|${offset}|${officialsOffset}`
  const [dataState, setDataState] = useState<{
    key: string
    contracts: { items: ContractItem[]; total: number }
    subsidies: { items: SubsidyItem[]; total: number }
    companies: { items: CompanyItem[]; total: number }
    boeEvents: BoeEventItem[]
    electoral: { items: ElectoralCandidacyItem[]; total: number }
    officials: { items: PublicOfficialItem[]; total: number }
    organisms: { items: OrganismItem[]; total: number }
    failed?: boolean
  }>()

  const [expandedContract, setExpandedContract] = useState<ContractDetail>()
  const [loadingContractId, setLoadingContractId] = useState<string>()
  const [pliegoError, setPliegoError] = useState<string>()

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(query.trim())
    }, 220)
    return () => window.clearTimeout(timer)
  }, [query])

  useEffect(() => {
    let cancelled = false

    const run = async () => {
      const empty = {
        contracts: { items: [] as ContractItem[], total: 0 },
        subsidies: { items: [] as SubsidyItem[], total: 0 },
        companies: { items: [] as CompanyItem[], total: 0 },
        boeEvents: [] as BoeEventItem[],
        electoral: { items: [] as ElectoralCandidacyItem[], total: 0 },
        officials: { items: [] as PublicOfficialItem[], total: 0 },
        organisms: { items: [] as OrganismItem[], total: 0 },
      }
      try {
        if (activeTab === 'contracts') {
          const res = await investigationApi.contracts({
            q: debouncedQuery || undefined,
            ccaa: filters.ccaa || undefined,
            scope: filters.scope || undefined,
            minor_only: minorOnly || undefined,
            year: contractYear ? Number(contractYear) : undefined,
            limit: PAGE_SIZE,
            offset,
          })
          if (!cancelled) {
            setDataState({ key: requestKey, ...empty, contracts: { items: res.items, total: res.total } })
          }
        } else if (activeTab === 'subsidies') {
          const res = await investigationApi.subsidies({
            q: debouncedQuery || undefined,
            ccaa: filters.ccaa || undefined,
            scope: filters.scope || undefined,
            masked_only: maskedOnly || undefined,
            limit: PAGE_SIZE,
            offset,
          })
          if (!cancelled) {
            setDataState({ key: requestKey, ...empty, subsidies: { items: res.items, total: res.total } })
          }
        } else if (activeTab === 'companies') {
          const [compRes, boeRes] = await Promise.all([
            investigationApi.companies({
              q: debouncedQuery || undefined,
              status: companyStatus || undefined,
              limit: PAGE_SIZE,
              offset,
            }),
            investigationApi.boe({
              q: debouncedQuery || undefined,
              limit: 12,
              offset: 0,
            }),
          ])
          if (!cancelled) {
            setDataState({
              key: requestKey,
              ...empty,
              companies: { items: compRes.items, total: compRes.total },
              boeEvents: boeRes.items,
            })
          }
        } else if (activeTab === 'electoral') {
          const [elRes, offRes] = await Promise.all([
            investigationApi.electoral({
              q: debouncedQuery || undefined,
              year: electoralYear ? Number(electoralYear) : undefined,
              limit: PAGE_SIZE,
              offset,
            }),
            investigationApi.officials({
              q: debouncedQuery || undefined,
              active_only: activeOfficialsOnly || undefined,
              limit: PAGE_SIZE,
              offset: officialsOffset,
            }),
          ])
          if (!cancelled) {
            setDataState({
              key: requestKey,
              ...empty,
              electoral: { items: elRes.items, total: elRes.total },
              officials: { items: offRes.items, total: offRes.total },
            })
          }
        } else if (activeTab === 'organisms') {
          const res = await investigationApi.organisms({
            q: debouncedQuery || undefined,
            ccaa: filters.ccaa || undefined,
            admin_level: adminLevel || undefined,
            limit: PAGE_SIZE,
            offset,
          })
          if (!cancelled) {
            setDataState({ key: requestKey, ...empty, organisms: { items: res.items, total: res.total } })
          }
        }
      } catch {
        if (!cancelled) setDataState({ key: requestKey, ...empty, failed: true })
      }
    }

    run()
    return () => {
      cancelled = true
    }
  }, [
    requestKey,
    activeTab,
    debouncedQuery,
    filters.ccaa,
    filters.scope,
    minorOnly,
    contractYear,
    electoralYear,
    maskedOnly,
    companyStatus,
    activeOfficialsOnly,
    adminLevel,
    offset,
    officialsOffset,
  ])

  const loading = dataState?.key !== requestKey
  const failed = Boolean(dataState?.key === requestKey && dataState.failed)
  const contracts = dataState?.key === requestKey ? dataState.contracts : { items: [], total: 0 }
  const subsidies = dataState?.key === requestKey ? dataState.subsidies : { items: [], total: 0 }
  const companies = dataState?.key === requestKey ? dataState.companies : { items: [], total: 0 }
  const boeEvents = dataState?.key === requestKey ? dataState.boeEvents : []
  const electoral = dataState?.key === requestKey ? dataState.electoral : { items: [], total: 0 }
  const officials = dataState?.key === requestKey ? dataState.officials : { items: [], total: 0 }
  const organisms = dataState?.key === requestKey ? dataState.organisms : { items: [], total: 0 }

  const toggleContractPliegos = async (contractId: string) => {
    setPliegoError(undefined)
    if (expandedContract?.contract.id === contractId) {
      setExpandedContract(undefined)
      return
    }
    setLoadingContractId(contractId)
    try {
      const detail = await investigationApi.contractDetail(contractId)
      setExpandedContract(detail)
    } catch (err) {
      setPliegoError(
        err instanceof Error
          ? `${copy.investigation.explorer.pliegoError} (${err.message})`
          : copy.investigation.explorer.pliegoError,
      )
    } finally {
      setLoadingContractId(undefined)
    }
  }

  const totalForPagination =
    activeTab === 'contracts'
      ? contracts.total
      : activeTab === 'subsidies'
        ? subsidies.total
        : activeTab === 'companies'
          ? companies.total
          : activeTab === 'electoral'
            ? electoral.total
            : organisms.total

  const currentItemsLength =
    activeTab === 'contracts'
      ? contracts.items.length
      : activeTab === 'subsidies'
        ? subsidies.items.length
        : activeTab === 'companies'
          ? companies.items.length
          : activeTab === 'electoral'
            ? electoral.items.length
            : organisms.items.length

  const tabItems: { id: ExplorerTab; label: string }[] = [
    { id: 'contracts', label: copy.investigation.explorer.tabs.contracts },
    { id: 'subsidies', label: copy.investigation.explorer.tabs.subsidies },
    { id: 'companies', label: copy.investigation.explorer.tabs.companies },
    { id: 'electoral', label: copy.investigation.explorer.tabs.electoral },
    { id: 'organisms', label: copy.investigation.explorer.tabs.organisms },
  ]

  return (
    <div className="inv-view">
      <header className="inv-header">
        <div>
          <h1>{copy.investigation.explorer.title}</h1>
          <p>{copy.investigation.explorer.subtitle}</p>
        </div>
        <span className="inv-total-pill">{copy.investigation.explorer.results(totalForPagination)}</span>
      </header>

      <div className="inv-tabs-row">
        <Segmented
          label={copy.investigation.explorer.title}
          items={tabItems}
          value={activeTab}
          control="segmented"
          onChange={(next) => {
            const nextTab = next as ExplorerTab
            setLocalTab(nextTab)
            navigateHash(explorerTabHref(nextTab))
          }}
        />
      </div>

      <div className="inv-filter-bar">
        <div className="inv-explorer-search">
          <svg className="search-icon" viewBox="0 0 24 24" width="15" height="15" aria-hidden="true">
            <circle cx="10.5" cy="10.5" r="6" fill="none" stroke="currentColor" strokeWidth="2" />
            <path d="m15 15 5 5" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
          </svg>
          <input
            type="search"
            placeholder={copy.investigation.explorer.searchPlaceholder}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>

        {activeTab === 'contracts' && (
          <>
            <label className="inv-inline-check">
              <input
                type="checkbox"
                checked={minorOnly}
                onChange={(e) => setMinorOnly(e.target.checked)}
              />
              <span>{copy.investigation.explorer.minorOnly}</span>
            </label>
            <label className="inv-filter-field">
              <span>{copy.investigation.explorer.yearLabel}</span>
              <input
                type="number"
                min={2010}
                max={2030}
                placeholder={copy.investigation.explorer.allYears}
                value={contractYear}
                onChange={(e) => setContractYear(e.target.value)}
                className="inv-year-input"
              />
            </label>
          </>
        )}

        {activeTab === 'subsidies' && (
          <label className="inv-inline-check">
            <input
              type="checkbox"
              checked={maskedOnly}
              onChange={(e) => setMaskedOnly(e.target.checked)}
            />
            <span>{copy.investigation.explorer.maskedOnly}</span>
          </label>
        )}

        {activeTab === 'companies' && (
          <label className="inv-filter-field">
            <span>{copy.investigation.explorer.statusLabel}</span>
            <select value={companyStatus} onChange={(e) => setCompanyStatus(e.target.value)}>
              <option value="">{copy.investigation.explorer.allCompanyStatuses}</option>
              <option value="active">Activa</option>
              <option value="dissolved">Disuelta</option>
              <option value="insolvent">Concursal</option>
              <option value="unknown">Desconocido</option>
            </select>
          </label>
        )}

        {activeTab === 'electoral' && (
          <>
            <label className="inv-inline-check">
              <input
                type="checkbox"
                checked={activeOfficialsOnly}
                onChange={(e) => setActiveOfficialsOnly(e.target.checked)}
              />
              <span>{copy.investigation.explorer.activeOnly}</span>
            </label>
            <label className="inv-filter-field">
              <span>{copy.investigation.explorer.yearLabel}</span>
              <input
                type="number"
                min={1977}
                max={2030}
                placeholder={copy.investigation.explorer.allYears}
                value={electoralYear}
                onChange={(e) => setElectoralYear(e.target.value)}
                className="inv-year-input"
              />
            </label>
          </>
        )}

        {activeTab === 'organisms' && (
          <label className="inv-filter-field">
            <span>{copy.investigation.explorer.columns.adminLevel}</span>
            <select value={adminLevel} onChange={(e) => setAdminLevel(e.target.value)}>
              <option value="">Todos</option>
              <option value="age">AGE (Estado)</option>
              <option value="ccaa">Autonómico</option>
              <option value="local">Local / Municipal</option>
              <option value="universidad">Universidad</option>
              <option value="institucional">Institucional</option>
            </select>
          </label>
        )}
      </div>

      {failed ? (
        <div className="inv-empty-card">
          <p>{copy.investigation.unavailableApi}</p>
        </div>
      ) : loading ? (
        <p className="inv-muted-msg">{copy.investigation.loading}</p>
      ) : (
        <>
          {activeTab === 'contracts' && (
            <>
              {contracts.items.length === 0 ? (
                <div className="inv-empty-card">
                  <p>{copy.investigation.explorer.empty}</p>
                </div>
              ) : (
                <div className="inv-table-wrap">
                  <table className="inv-table">
                    <thead>
                      <tr>
                        <th>{copy.investigation.explorer.columns.contract}</th>
                        <th>{copy.investigation.explorer.columns.organism}</th>
                        <th>{copy.investigation.explorer.columns.winner}</th>
                        <th>{copy.investigation.explorer.columns.procedure}</th>
                        <th className="is-number">{copy.investigation.explorer.columns.amount}</th>
                        <th>{copy.investigation.explorer.columns.date}</th>
                        <th />
                      </tr>
                    </thead>
                    <tbody>
                      {contracts.items.map((c) => {
                        const isExpanded = expandedContract?.contract.id === c.id
                        return (
                          <tr key={c.id}>
                            <td>
                              <div className="inv-cell-main">
                                <a href={entityDossierHref('contract', c.id)} className="inv-row-link">
                                  {c.title}
                                </a>
                                <span className="inv-cell-sub">
                                  {c.expediente || c.external_id} · {ccaaName(c.ccaa_code)}
                                  {c.cpv_code ? ` · CPV ${c.cpv_code}` : ''}
                                </span>
                              </div>
                            </td>
                            <td>
                              <a href={entityDossierHref('organism', c.organism_id)} className="inv-entity-link">
                                {c.organism_name || c.organism_id}
                              </a>
                            </td>
                            <td>
                              {c.winner_company_id ? (
                                <a
                                  href={entityDossierHref('company', c.winner_company_id)}
                                  className="inv-entity-link"
                                >
                                  {c.winner_name_raw || c.winner_company_name || c.winner_company_id}
                                </a>
                              ) : c.winner_person_id ? (
                                <a
                                  href={entityDossierHref('person', c.winner_person_id)}
                                  className="inv-entity-link"
                                >
                                  {c.winner_name_raw || c.winner_person_id}
                                </a>
                              ) : (
                                <span>{c.winner_name_raw || '—'}</span>
                              )}
                              {(c.winner_nif_raw || c.winner_company_nif) && (
                                <span className="inv-cell-sub">{c.winner_nif_raw || c.winner_company_nif}</span>
                              )}
                            </td>
                            <td>
                              <span className="chip">
                                {c.is_minor_contract ? 'Menor' : c.procedure_type || c.contract_type || '—'}
                              </span>
                            </td>
                            <td className="is-number">
                              {formatEuros(c.award_amount ?? c.estimated_value ?? c.budget_no_vat)}
                            </td>
                            <td>{formatDateShort(c.awarded_at ?? c.published_at)}</td>
                            <td>
                              <button
                                type="button"
                                className="inv-btn-sm"
                                disabled={loadingContractId === c.id}
                                onClick={() => toggleContractPliegos(c.id)}
                              >
                                {isExpanded
                                  ? copy.investigation.explorer.hidePliegos
                                  : copy.investigation.explorer.viewPliegos}
                              </button>
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              )}

              {pliegoError && <p className="inv-notice is-error">{pliegoError}</p>}

              {expandedContract && (
                <section className="inv-card inv-pliego-drawer">
                  <div className="inv-script-header">
                    <div>
                      <h2>
                        {copy.investigation.explorer.pliegosHeading}: {expandedContract.contract.title}
                      </h2>
                      <p className="inv-script-meta">
                        {expandedContract.contract.expediente || expandedContract.contract.external_id} ·{' '}
                        {expandedContract.organism?.name ?? expandedContract.contract.organism_id}
                      </p>
                    </div>
                    <button
                      type="button"
                      className="inv-secondary-btn"
                      onClick={() => setExpandedContract(undefined)}
                    >
                      {copy.detail.close}
                    </button>
                  </div>
                  {expandedContract.documents.length === 0 ? (
                    <p className="inv-muted-msg">{copy.investigation.explorer.noPliegos}</p>
                  ) : (
                    <ul className="inv-evidence-list">
                      {expandedContract.documents.map((doc) => {
                        const clauses = parseJsonSafe<Record<string, unknown>>(doc.clauses_json, {})
                        return (
                          <li key={doc.id} className="inv-evidence-item">
                            <div className="inv-evidence-top">
                              <span className="inv-hit-kind">{doc.doc_type}</span>
                              {doc.mime_type && <span className="chip">{doc.mime_type}</span>}
                              {doc.document_hash && (
                                <code className="inv-code-muted">{doc.document_hash.slice(0, 12)}…</code>
                              )}
                            </div>
                            <strong>{doc.title}</strong>
                            {doc.extracted_text_summary && (
                              <p className="inv-prose">{doc.extracted_text_summary}</p>
                            )}
                            {Object.keys(clauses).length > 0 && (
                              <pre className="inv-clauses-pre">{JSON.stringify(clauses, null, 2)}</pre>
                            )}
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
                        )
                      })}
                    </ul>
                  )}
                </section>
              )}
            </>
          )}

          {activeTab === 'subsidies' && (
            <>
              {subsidies.items.length === 0 ? (
                <div className="inv-empty-card">
                  <p>{copy.investigation.explorer.empty}</p>
                </div>
              ) : (
                <div className="inv-table-wrap">
                  <table className="inv-table">
                    <thead>
                      <tr>
                        <th>{copy.investigation.explorer.columns.subsidyTitle}</th>
                        <th>{copy.investigation.explorer.columns.organism}</th>
                        <th>{copy.investigation.explorer.columns.beneficiary}</th>
                        <th className="is-number">{copy.investigation.explorer.columns.amount}</th>
                        <th>{copy.investigation.explorer.columns.date}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {subsidies.items.map((s) => (
                        <tr key={s.id}>
                          <td>
                            <div className="inv-cell-main">
                              <a href={entityDossierHref('subsidy', s.id)} className="inv-row-link">
                                {s.title}
                              </a>
                              <span className="inv-cell-sub">
                                {s.bdns_convocatoria_id ? `BDNS ${s.bdns_convocatoria_id} · ` : ''}
                                {ccaaName(s.ccaa_code)}
                                {s.instrument ? ` · ${s.instrument}` : ''}
                              </span>
                            </div>
                          </td>
                          <td>
                            <a href={entityDossierHref('organism', s.organism_id)} className="inv-entity-link">
                              {s.organism_name || s.organism_id}
                            </a>
                          </td>
                          <td>
                            {s.beneficiary_company_id ? (
                              <a
                                href={entityDossierHref('company', s.beneficiary_company_id)}
                                className="inv-entity-link"
                              >
                                {s.beneficiary_name_raw || s.beneficiary_company_name || s.beneficiary_company_id}
                              </a>
                            ) : s.beneficiary_person_id ? (
                              <a
                                href={entityDossierHref('person', s.beneficiary_person_id)}
                                className="inv-entity-link"
                              >
                                {s.beneficiary_name_raw || s.beneficiary_person_id}
                              </a>
                            ) : (
                              <span>{s.beneficiary_name_raw || 'Enmascarado'}</span>
                            )}
                            {Boolean(s.is_masked_beneficiary) && (
                              <span className="inv-badge is-sev-medium">Enmascarado</span>
                            )}
                          </td>
                          <td className="is-number">{formatEuros(s.amount ?? s.equivalent_aid)}</td>
                          <td>{formatDateShort(s.granted_at ?? s.registered_at)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          )}

          {activeTab === 'companies' && (
            <div className="inv-stack">
              {companies.items.length === 0 ? (
                <div className="inv-empty-card">
                  <p>{copy.investigation.explorer.empty}</p>
                </div>
              ) : (
                <div className="inv-table-wrap">
                  <table className="inv-table">
                    <thead>
                      <tr>
                        <th>{copy.investigation.explorer.columns.company}</th>
                        <th>{copy.investigation.explorer.columns.domicilio}</th>
                        <th className="is-number">{copy.investigation.explorer.columns.capital}</th>
                        <th>{copy.investigation.explorer.columns.date}</th>
                        <th>{copy.investigation.explorer.columns.status}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {companies.items.map((comp) => (
                        <tr key={comp.id}>
                          <td>
                            <div className="inv-cell-main">
                              <a href={entityDossierHref('company', comp.id)} className="inv-row-link">
                                {comp.name}
                              </a>
                              <span className="inv-cell-sub">
                                {comp.nif ? `NIF ${comp.nif}` : comp.borme_hoja_registral || comp.id}
                              </span>
                            </div>
                          </td>
                          <td>{comp.domicilio || '—'}</td>
                          <td className="is-number">{formatEuros(comp.capital_euros)}</td>
                          <td>{formatDateShort(comp.constitution_date)}</td>
                          <td>
                            <span className="chip">{comp.status}</span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              {boeEvents.length > 0 && (
                <section className="inv-card">
                  <h2>{copy.investigation.explorer.boeSection}</h2>
                  <ul className="inv-evidence-list">
                    {boeEvents.map((ev) => (
                      <li key={ev.id} className="inv-evidence-item">
                        <div className="inv-evidence-top">
                          <span className="inv-hit-kind">{ev.gazette}</span>
                          {ev.section && <span className="chip">Sec. {ev.section}</span>}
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
          )}

          {activeTab === 'electoral' && (
            <div className="inv-stack">
              <section className="inv-card">
                <h2>
                  {copy.investigation.explorer.electoralSection} ({electoral.total})
                </h2>
                {electoral.items.length === 0 ? (
                  <p className="inv-muted-msg">{copy.investigation.explorer.empty}</p>
                ) : (
                  <div className="inv-table-wrap">
                    <table className="inv-table">
                      <thead>
                        <tr>
                          <th>{copy.investigation.explorer.columns.candidate}</th>
                          <th>{copy.investigation.explorer.columns.partyOrRole}</th>
                          <th>{copy.investigation.explorer.columns.electionOrOrg}</th>
                          <th>{copy.investigation.explorer.columns.date}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {electoral.items.map((el) => (
                          <tr key={el.id}>
                            <td>
                              <a href={entityDossierHref('person', el.person_id)} className="inv-row-link">
                                {el.candidate_name_raw}
                              </a>
                            </td>
                            <td>
                              {el.party_name}
                              {el.position_order ? ` (#${el.position_order})` : ''}
                            </td>
                            <td>
                              {el.election_type} {el.year}
                              {el.constituency_name ? ` · ${el.constituency_name}` : ''}
                            </td>
                            <td>{formatDateShort(el.election_date)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>

              <section className="inv-card">
                <h2>
                  {copy.investigation.explorer.officialsSection} ({officials.total})
                </h2>
                {officials.items.length === 0 ? (
                  <p className="inv-muted-msg">{copy.investigation.explorer.empty}</p>
                ) : (
                  <div className="inv-table-wrap">
                    <table className="inv-table">
                      <thead>
                        <tr>
                          <th>{copy.investigation.explorer.columns.candidate}</th>
                          <th>{copy.investigation.explorer.columns.partyOrRole}</th>
                          <th>{copy.investigation.explorer.columns.electionOrOrg}</th>
                          <th>{copy.investigation.explorer.columns.status}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {officials.items.map((off) => (
                          <tr key={off.id}>
                            <td>
                              <a href={entityDossierHref('person', off.person_id)} className="inv-row-link">
                                {off.full_name_raw}
                              </a>
                            </td>
                            <td>
                              <div>{off.role_title}</div>
                              <span className="inv-cell-sub">{off.role_category}</span>
                            </td>
                            <td>
                              {off.organism_id ? (
                                <a
                                  href={entityDossierHref('organism', off.organism_id)}
                                  className="inv-entity-link"
                                >
                                  {off.organism_name || off.organism_id}
                                </a>
                              ) : (
                                '—'
                              )}
                              {off.post_cessation_activity && (
                                <span className="inv-cell-sub">Post-cese: {off.post_cessation_activity}</span>
                              )}
                            </td>
                            <td>
                              <span className="chip">{off.is_active ? 'Activo' : 'Cesado'}</span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
                {officials.total > PAGE_SIZE && (
                  <div className="inv-pagination inv-sub-pagination">
                    <button
                      type="button"
                      className="inv-secondary-btn"
                      disabled={officialsOffset === 0}
                      onClick={() => setOfficialsOffset((o) => Math.max(0, o - PAGE_SIZE))}
                    >
                      {copy.investigation.explorer.prev}
                    </button>
                    <span>
                      {copy.investigation.explorer.pageInfo(
                        officialsOffset + 1,
                        Math.min(officialsOffset + officials.items.length, officials.total),
                        officials.total,
                      )}
                    </span>
                    <button
                      type="button"
                      className="inv-secondary-btn"
                      disabled={officialsOffset + PAGE_SIZE >= officials.total}
                      onClick={() => setOfficialsOffset((o) => o + PAGE_SIZE)}
                    >
                      {copy.investigation.explorer.next}
                    </button>
                  </div>
                )}
              </section>
            </div>
          )}

          {activeTab === 'organisms' && (
            <>
              {organisms.items.length === 0 ? (
                <div className="inv-empty-card">
                  <p>{copy.investigation.explorer.empty}</p>
                </div>
              ) : (
                <div className="inv-table-wrap">
                  <table className="inv-table">
                    <thead>
                      <tr>
                        <th>{copy.investigation.explorer.columns.organism}</th>
                        <th>{copy.investigation.explorer.columns.dir3}</th>
                        <th>{copy.investigation.explorer.columns.adminLevel}</th>
                        <th>{copy.investigation.sidebar.ccaa}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {organisms.items.map((org) => (
                        <tr key={org.id}>
                          <td>
                            <a href={entityDossierHref('organism', org.id)} className="inv-row-link">
                              {org.name}
                            </a>
                          </td>
                          <td>
                            <code>{org.dir3_code || '—'}</code>
                            {org.nif && <span className="inv-cell-sub">NIF {org.nif}</span>}
                          </td>
                          <td>
                            <span className="chip">{org.admin_level || org.organism_type || '—'}</span>
                          </td>
                          <td>{ccaaName(org.ccaa_code)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          )}

          {totalForPagination > PAGE_SIZE && (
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
                  Math.min(offset + currentItemsLength, totalForPagination),
                  totalForPagination,
                )}
              </span>
              <button
                type="button"
                className="inv-secondary-btn"
                disabled={offset + PAGE_SIZE >= totalForPagination}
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
