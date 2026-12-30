export type InvestigationEntityKind =
  | 'organism'
  | 'company'
  | 'person'
  | 'contract'
  | 'subsidy'
  | 'boe_event'
  | 'territory'

export type InvestigationSubview = 'alerts' | 'alert' | 'explorer' | 'dossier' | 'links' | 'coverage'

export type ExplorerTab = 'contracts' | 'subsidies' | 'companies' | 'electoral' | 'organisms'

export type AlertSeverity = 'low' | 'medium' | 'high' | 'critical'
export type AlertStatus = 'new' | 'investigated' | 'confirmed' | 'dismissed'
export type LinkKind = 'direct' | 'inferred_weak'

export interface InvestigationSummaryCounts {
  public_organisms: number
  companies: number
  people: number
  contracts: number
  tender_documents: number
  subsidies: number
  boe_events: number
  electoral_candidacies: number
  public_officials: number
  entity_links_direct: number
  entity_links_weak: number
  alerts_total: number
  alerts_new: number
  alerts_investigated: number
  alerts_confirmed: number
  web_sources: number
}

export interface AgentRunRecord {
  id: string
  trigger: string
  prompt: string | null
  status: string
  started_at: string
  finished_at: string | null
  scripts_generated: number
  scripts_succeeded: number
  scripts_failed: number
  alerts_emitted: number
  error_message: string | null
}

export interface InvestigationSummary {
  db_exists: boolean
  counts: InvestigationSummaryCounts
  last_agent_run: AgentRunRecord | null
  last_ingestion_at: string | null
}

export interface SourceRecord {
  id: string
  name: string
  domain: string
  scope: string
  ccaa_code: string | null
  territory_id: string | null
  portal_url: string | null
  api_url: string | null
  license: string | null
  coverage_status: string
  coverage_notes: string | null
  last_synced_at: string | null
}

export interface TerritorialCoverageItem {
  ccaa_code: string | null
  ccaa_name: string
  territory_id: string | null
  procurement_count: number
  subsidies_count: number
  organisms_count: number
  status: string
}

export interface IngestionRunRecord {
  id: string
  source_id: string
  pipeline_name: string
  started_at: string
  finished_at: string | null
  status: string
  extracted_at: string
  raw_path: string | null
  raw_sha256: string | null
  records_read: number
  records_upserted: number
  records_skipped: number
  error_message: string | null
}

export interface CoverageResponse {
  sources: SourceRecord[]
  territorial_coverage: TerritorialCoverageItem[]
  recent_runs: IngestionRunRecord[]
}

export interface SearchHit {
  entity_kind: string
  entity_id: string
  title: string
  subtitle: string
  snippet: string
}

export interface SearchResponse {
  items: SearchHit[]
  total: number
}

export interface PagedResponse<T> {
  items: T[]
  total: number
  limit: number
  offset: number
}

export interface ContractItem {
  id: string
  external_id: string
  expediente: string | null
  source_scope: string
  ccaa_code: string | null
  organism_id: string
  organism_name?: string | null
  territory_id: string | null
  title: string
  contract_type: string | null
  procedure_type: string | null
  status_code: string | null
  cpv_code: string | null
  nuts_code: string | null
  estimated_value: number | null
  budget_no_vat: number | null
  budget_with_vat: number | null
  award_amount: number | null
  award_amount_with_vat: number | null
  num_offers: number | null
  is_minor_contract: number
  is_emergency: number
  published_at: string | null
  awarded_at: string | null
  winner_company_id: string | null
  winner_company_name?: string | null
  winner_company_nif?: string | null
  winner_person_id: string | null
  winner_name_raw: string | null
  winner_nif_raw: string | null
  source_url: string | null
  source_id: string
  documents_count?: number
}

export interface TenderDocumentItem {
  id: string
  contract_id: string
  doc_type: string
  title: string
  document_url: string | null
  document_hash: string | null
  mime_type: string | null
  published_at: string | null
  extracted_text_summary: string | null
  clauses_json: string | null
  source_id: string
  extracted_at: string
}

export interface ContractDetail {
  contract: ContractItem
  organism: OrganismItem | null
  winner_company: CompanyItem | null
  winner_person: PersonItem | null
  documents: TenderDocumentItem[]
}

export interface SubsidyItem {
  id: string
  bdns_convocatoria_id: string | null
  cod_concesion: string | null
  source_scope: string
  ccaa_code: string | null
  organism_id: string
  organism_name?: string | null
  territory_id: string | null
  beneficiary_company_id: string | null
  beneficiary_company_name?: string | null
  beneficiary_company_nif?: string | null
  beneficiary_person_id: string | null
  beneficiary_name_raw: string | null
  beneficiary_nif_raw: string | null
  is_masked_beneficiary: number
  title: string
  instrument: string | null
  amount: number | null
  equivalent_aid: number | null
  granted_at: string | null
  registered_at: string | null
  regulatory_url: string | null
  source_url: string | null
  source_id: string
}

export interface BoeEventItem {
  id: string
  gazette: string
  section: string | null
  published_at: string
  boe_id: string | null
  title: string
  department_name: string | null
  organism_id: string | null
  territory_id: string | null
  event_type: string
  summary_text: string | null
  source_url: string
  source_id: string
}

export interface CompanyItem {
  id: string
  nif: string | null
  name: string
  borme_hoja_registral: string | null
  province_code: string | null
  territory_id: string | null
  domicilio: string | null
  constitution_date: string | null
  capital_euros: number | null
  status: string
  is_sme: number | null
  source_id: string
}

export interface PersonItem {
  id: string
  full_name: string | null
  dni_masked: string | null
  borme_persona_hash: string | null
  is_deanonymized: number
  deanonymized_method: string | null
  homonym_risk: number
}

export interface OrganismItem {
  id: string
  dir3_code: string | null
  nif: string | null
  name: string
  admin_level: string | null
  organism_type: string | null
  parent_dir3: string | null
  parent_id: string | null
  territory_id: string | null
  ccaa_code: string | null
  province_code: string | null
  municipality_code: string | null
  source_id: string
}

export interface ElectoralCandidacyItem {
  id: string
  election_type: string
  election_date: string
  year: number
  territory_id: string | null
  territory_name?: string | null
  constituency_name: string | null
  party_code: string | null
  party_name: string
  person_id: string
  candidate_name_raw: string
  position_order: number | null
  is_substitute: number
  elected: number | null
  source_url: string | null
  source_id: string
}

export interface PublicOfficialItem {
  id: string
  person_id: string
  full_name_raw: string
  role_title: string
  role_category: string
  organism_id: string | null
  organism_name?: string | null
  territory_id: string | null
  start_date: string | null
  end_date: string | null
  is_active: number
  annual_remuneration: number | null
  post_cessation_activity: string | null
  source_url: string | null
  source_id: string
}

export interface CompanyRoleItem {
  id: string
  company_id: string
  company_name?: string | null
  person_id: string
  person_name?: string | null
  full_name?: string | null
  is_deanonymized?: number
  role: string
  action_type: string
  borme_date: string | null
  boe_event_id: string | null
  is_active_inferred: number
}

export interface EntityAliasItem {
  id: string
  entity_kind: string
  entity_id: string
  alias_name: string
  identifier_type: string | null
  identifier_value: string | null
  source_id: string
  confidence: number
}

export interface EntityLinkItem {
  id: string
  src_type: string
  src_id: string
  dst_type: string
  dst_id: string
  src_label?: string | null
  dst_label?: string | null
  peer_type?: string
  peer_id?: string
  peer_label?: string | null
  direction?: string
  link_kind: LinkKind
  relation_code: string
  confidence: number
  hop_count: number
  path?: unknown[] | string
  path_json?: string
  evidence?: Record<string, unknown> | string
  evidence_json?: string
  created_by: string
  created_at?: string
}

export interface AlertItem {
  id: string
  run_id: string
  script_id: string
  title: string
  pattern_type: string
  severity: AlertSeverity
  status: AlertStatus
  summary: string
  reasoning: string
  query_or_script_ref: string
  metrics_json: string
  metrics?: Record<string, unknown>
  confidence: number
  web_investigation_summary: string | null
  created_at: string
  investigated_at: string | null
  evidence_count?: number
  web_sources_count?: number
}

export interface AgentScriptRecord {
  id: string
  run_id: string
  name: string
  hypothesis: string
  language: 'python' | 'sql'
  code: string
  ast_verified: number
  generator: string
  exit_code: number | null
  duration_ms: number | null
  stdout_excerpt: string | null
  stderr_excerpt: string | null
  created_at: string
}

export interface AlertEvidenceRecord {
  id: string
  alert_id: string
  record_table: string
  record_id: string
  entity_type: string | null
  entity_id: string | null
  role_in_alert: string
  snapshot_json: string
  snapshot?: Record<string, unknown>
}

export interface AlertWebSource {
  id: string
  alert_id: string
  query_used: string
  url: string
  resolved_url: string | null
  domain: string
  title: string
  snippet: string
  http_status: number
  content_sha256: string
  fetched_at: string
  relevance_score: number
  source_kind: string
}

export interface AlertDetail {
  alert: AlertItem
  script: AgentScriptRecord | null
  evidence_records: AlertEvidenceRecord[]
  web_sources: AlertWebSource[]
}

export interface EntityDossier {
  kind: string
  id: string
  entity: Record<string, unknown>
  aliases: EntityAliasItem[]
  direct_links: EntityLinkItem[]
  inferred_weak_links: EntityLinkItem[]
  contracts: ContractItem[]
  subsidies: SubsidyItem[]
  company_roles: CompanyRoleItem[]
  electoral_candidacies: ElectoralCandidacyItem[]
  public_officials: PublicOfficialItem[]
  boe_events: BoeEventItem[]
  alerts: AlertItem[]
}

export interface TerritoryInvestigationSummary {
  found: boolean
  territory_id: string
  counts: {
    organisms: number
    contracts: number
    subsidies: number
    companies: number
    electoral_candidacies: number
    public_officials: number
    alerts: number
  }
}

export interface GraphNode {
  type: string
  id: string
  label: string
  subtitle: string
  hop: number
  [key: string]: unknown
}

export interface GraphPath {
  target: { type: string; id: string; label: string }
  hops: number
  contains_inferred: boolean
  nodes: { type: string; id: string }[]
  edge_ids: string[]
}

export interface GraphExploreResponse {
  found?: boolean
  root: { type: string; id: string; label?: string; subtitle?: string }
  nodes: GraphNode[]
  edges: EntityLinkItem[]
  paths: GraphPath[]
}

export interface ScheduledJob {
  id: string
  name: string
  job_type: 'ingest_and_link' | 'agent_sweep' | 'investigate_pending_alerts' | string
  interval_minutes: number
  config_json: string
  config?: Record<string, unknown>
  enabled: boolean | number
  last_run_at: string | null
  next_run_at: string | null
  last_status: string | null
}

export interface AgentSweepResult {
  run_id: string
  status: string
  scripts_generated?: number
  scripts_succeeded?: number
  scripts_failed?: number
  alerts_emitted?: number
  investigated_alerts?: number
  [key: string]: unknown
}

export interface InvestigationFilters {
  ccaa: string
  scope: '' | 'state' | 'ccaa' | 'local'
}
