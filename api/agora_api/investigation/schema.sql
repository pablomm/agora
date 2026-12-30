PRAGMA foreign_keys = ON;

-- 1. Provenance & Source Registry
CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  domain TEXT NOT NULL,                -- procurement | subsidy | boe_borme | organism | electoral | official
  scope TEXT NOT NULL,                 -- state | ccaa | local
  ccaa_code TEXT,                      -- '01'..'19' or NULL for state
  territory_id TEXT REFERENCES territories(id),
  portal_url TEXT,
  api_url TEXT,
  license TEXT,
  coverage_status TEXT NOT NULL DEFAULT 'configured',
  coverage_notes TEXT,
  last_synced_at TEXT
);

CREATE TABLE IF NOT EXISTS ingestion_runs (
  id TEXT PRIMARY KEY,
  source_id TEXT NOT NULL REFERENCES sources(id),
  pipeline_name TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,                -- running | success | failed
  extracted_at TEXT NOT NULL,
  raw_path TEXT,
  raw_sha256 TEXT,
  records_read INTEGER NOT NULL DEFAULT 0,
  records_upserted INTEGER NOT NULL DEFAULT 0,
  records_skipped INTEGER NOT NULL DEFAULT 0,
  error_message TEXT,
  meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_ingestion_runs_source ON ingestion_runs(source_id, started_at);

-- 2. Territorial Anchor (synced top-down from catalog.sqlite / territorial_units.parquet)
CREATE TABLE IF NOT EXISTS territories (
  id TEXT PRIMARY KEY,                 -- es:country:es, es:ine:ccaa:13, es:ine:prov:28, es:ine:mun:28079
  level TEXT NOT NULL,
  code TEXT NOT NULL,
  name TEXT NOT NULL,
  parent_id TEXT REFERENCES territories(id),
  ccaa_code TEXT,
  province_code TEXT,
  nuts_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_territories_level_code ON territories(level, code);
CREATE INDEX IF NOT EXISTS idx_territories_parent ON territories(parent_id);

-- 3. Canonical Entities
CREATE TABLE IF NOT EXISTS public_organisms (
  id TEXT PRIMARY KEY,                 -- org:dir3:<DIR3> | org:nif:<NIF> | org:norm:<sha1_12>
  dir3_code TEXT UNIQUE,
  nif TEXT,
  name TEXT NOT NULL,
  name_norm TEXT NOT NULL,
  admin_level TEXT,                    -- age | ccaa | local | universidad | institucional
  organism_type TEXT,
  parent_dir3 TEXT,
  parent_id TEXT REFERENCES public_organisms(id),
  territory_id TEXT REFERENCES territories(id),
  ccaa_code TEXT,
  province_code TEXT,
  municipality_code TEXT,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
  raw_ref TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_organisms_nif ON public_organisms(nif);
CREATE INDEX IF NOT EXISTS idx_organisms_norm ON public_organisms(name_norm);
CREATE INDEX IF NOT EXISTS idx_organisms_territory ON public_organisms(territory_id);
CREATE INDEX IF NOT EXISTS idx_organisms_parent ON public_organisms(parent_id);
CREATE INDEX IF NOT EXISTS idx_organisms_parent_dir3 ON public_organisms(parent_dir3);

CREATE TABLE IF NOT EXISTS companies (
  id TEXT PRIMARY KEY,                 -- comp:nif:<NIF> | comp:borme:<prov>:<hoja> | comp:norm:<sha1_12>
  nif TEXT UNIQUE,
  name TEXT NOT NULL,
  name_norm TEXT NOT NULL,
  borme_hoja_registral TEXT,
  province_code TEXT,
  territory_id TEXT REFERENCES territories(id),
  domicilio TEXT,
  domicilio_norm TEXT,
  constitution_date TEXT,
  capital_euros REAL,
  status TEXT NOT NULL DEFAULT 'unknown', -- active | dissolved | insolvent | unknown
  is_sme INTEGER,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
  raw_ref TEXT,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_companies_norm ON companies(name_norm);
CREATE INDEX IF NOT EXISTS idx_companies_domicilio ON companies(domicilio_norm);
CREATE INDEX IF NOT EXISTS idx_companies_territory ON companies(territory_id);

CREATE TABLE IF NOT EXISTS people (
  id TEXT PRIMARY KEY,                 -- pers:norm:<sha1_12> | pers:hash:<borme_persona_hash>
  full_name TEXT,                      -- NULL only if unresolved pseudonymized BORME entry
  name_norm TEXT,
  dni_masked TEXT,
  borme_persona_hash TEXT,
  is_deanonymized INTEGER NOT NULL DEFAULT 1,
  deanonymized_method TEXT,            -- native | boe_pdf_xml_match | hash_lookup_verified | unresolved
  homonym_risk INTEGER NOT NULL DEFAULT 0,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_people_norm ON people(name_norm);
CREATE INDEX IF NOT EXISTS idx_people_hash ON people(borme_persona_hash);

CREATE TABLE IF NOT EXISTS entity_aliases (
  id TEXT PRIMARY KEY,
  entity_kind TEXT NOT NULL,           -- organism | company | person
  entity_id TEXT NOT NULL,
  alias_name TEXT NOT NULL,
  alias_norm TEXT NOT NULL,
  identifier_type TEXT,
  identifier_value TEXT,
  source_id TEXT NOT NULL REFERENCES sources(id),
  confidence REAL NOT NULL DEFAULT 1.0
);
CREATE INDEX IF NOT EXISTS idx_aliases_norm ON entity_aliases(entity_kind, alias_norm);
CREATE INDEX IF NOT EXISTS idx_aliases_entity ON entity_aliases(entity_kind, entity_id);

-- 4. Domain Fact Tables
CREATE TABLE IF NOT EXISTS contracts (
  id TEXT PRIMARY KEY,                 -- ctr:<source_prefix>:<external_id>
  external_id TEXT NOT NULL,
  expediente TEXT,
  source_scope TEXT NOT NULL,          -- state | ccaa | local
  ccaa_code TEXT,
  organism_id TEXT NOT NULL REFERENCES public_organisms(id),
  territory_id TEXT REFERENCES territories(id),
  title TEXT NOT NULL,
  contract_type TEXT,                  -- obras | servicios | suministros | concesion | privado
  procedure_type TEXT,                 -- abierto | negociado | menor | emergencia | marco
  status_code TEXT,
  cpv_code TEXT,
  nuts_code TEXT,
  estimated_value REAL,
  budget_no_vat REAL,
  budget_with_vat REAL,
  award_amount REAL,
  award_amount_with_vat REAL,
  num_offers INTEGER,
  is_minor_contract INTEGER NOT NULL DEFAULT 0,
  is_emergency INTEGER NOT NULL DEFAULT 0,
  published_at TEXT,
  awarded_at TEXT,
  updated_at TEXT,
  winner_company_id TEXT REFERENCES companies(id),
  winner_person_id TEXT REFERENCES people(id),
  winner_name_raw TEXT,
  winner_nif_raw TEXT,
  source_url TEXT,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
  extracted_at TEXT NOT NULL,
  raw_sha256 TEXT
);
CREATE INDEX IF NOT EXISTS idx_contracts_org ON contracts(organism_id);
CREATE INDEX IF NOT EXISTS idx_contracts_winner ON contracts(winner_company_id);
CREATE INDEX IF NOT EXISTS idx_contracts_winner_person ON contracts(winner_person_id);
CREATE INDEX IF NOT EXISTS idx_contracts_awarded ON contracts(awarded_at);
CREATE INDEX IF NOT EXISTS idx_contracts_ccaa ON contracts(ccaa_code);
CREATE INDEX IF NOT EXISTS idx_contracts_territory ON contracts(territory_id);

CREATE TABLE IF NOT EXISTS tender_documents (
  id TEXT PRIMARY KEY,                 -- doc:<contract_id>:<doc_type>:<sha1_8>
  contract_id TEXT NOT NULL REFERENCES contracts(id) ON DELETE CASCADE,
  doc_type TEXT NOT NULL,              -- PCAP | PPT | ACTA_ADJ | ANUNCIO | DOC_MOD | OTRO
  title TEXT NOT NULL,
  document_url TEXT,
  document_hash TEXT,
  mime_type TEXT,
  published_at TEXT,
  extracted_text_summary TEXT,
  clauses_json TEXT,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
  extracted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_docs_contract ON tender_documents(contract_id);

CREATE TABLE IF NOT EXISTS subsidies (
  id TEXT PRIMARY KEY,                 -- sub:<source_prefix>:<cod_concesion_or_key>
  bdns_convocatoria_id TEXT,
  cod_concesion TEXT,
  source_scope TEXT NOT NULL,          -- state | ccaa | local
  ccaa_code TEXT,
  organism_id TEXT NOT NULL REFERENCES public_organisms(id),
  territory_id TEXT REFERENCES territories(id),
  beneficiary_company_id TEXT REFERENCES companies(id),
  beneficiary_person_id TEXT REFERENCES people(id),
  beneficiary_name_raw TEXT,
  beneficiary_nif_raw TEXT,
  is_masked_beneficiary INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL,
  instrument TEXT,
  amount REAL,
  equivalent_aid REAL,
  granted_at TEXT,
  registered_at TEXT,
  regulatory_url TEXT,
  source_url TEXT,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
  extracted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_subsidies_org ON subsidies(organism_id);
CREATE INDEX IF NOT EXISTS idx_subsidies_comp ON subsidies(beneficiary_company_id);
CREATE INDEX IF NOT EXISTS idx_subsidies_person ON subsidies(beneficiary_person_id);
CREATE INDEX IF NOT EXISTS idx_subsidies_bdns ON subsidies(bdns_convocatoria_id);
CREATE INDEX IF NOT EXISTS idx_subsidies_ccaa ON subsidies(ccaa_code);

CREATE TABLE IF NOT EXISTS boe_events (
  id TEXT PRIMARY KEY,                 -- boe:<BOE-A-...> | borme:<pdf_filename>:<num_entrada>
  gazette TEXT NOT NULL,               -- BOE | BORME | CCAA_BO
  section TEXT,
  published_at TEXT NOT NULL,
  boe_id TEXT,
  title TEXT NOT NULL,
  department_name TEXT,
  organism_id TEXT REFERENCES public_organisms(id),
  territory_id TEXT REFERENCES territories(id),
  event_type TEXT NOT NULL,
  summary_text TEXT,
  source_url TEXT NOT NULL,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id),
  extracted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_boe_published ON boe_events(published_at);
CREATE INDEX IF NOT EXISTS idx_boe_org ON boe_events(organism_id);

CREATE TABLE IF NOT EXISTS company_roles (
  id TEXT PRIMARY KEY,
  company_id TEXT NOT NULL REFERENCES companies(id),
  person_id TEXT NOT NULL REFERENCES people(id),
  role TEXT NOT NULL,
  action_type TEXT NOT NULL,           -- nombramiento | cese | revocacion
  borme_date TEXT,
  boe_event_id TEXT REFERENCES boe_events(id),
  is_active_inferred INTEGER NOT NULL DEFAULT 1,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id)
);
CREATE INDEX IF NOT EXISTS idx_roles_company ON company_roles(company_id);
CREATE INDEX IF NOT EXISTS idx_roles_person ON company_roles(person_id);

CREATE TABLE IF NOT EXISTS electoral_candidacies (
  id TEXT PRIMARY KEY,
  election_type TEXT NOT NULL,         -- congreso | senado | municipales | europeas | autonomicas | cabildos
  election_date TEXT NOT NULL,
  year INTEGER NOT NULL,
  territory_id TEXT REFERENCES territories(id),
  constituency_name TEXT,
  party_code TEXT,
  party_name TEXT NOT NULL,
  person_id TEXT NOT NULL REFERENCES people(id),
  candidate_name_raw TEXT NOT NULL,
  position_order INTEGER,
  is_substitute INTEGER NOT NULL DEFAULT 0,
  elected INTEGER,
  boe_event_id TEXT REFERENCES boe_events(id),
  source_url TEXT,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id)
);
CREATE INDEX IF NOT EXISTS idx_electoral_person ON electoral_candidacies(person_id);
CREATE INDEX IF NOT EXISTS idx_electoral_territory ON electoral_candidacies(territory_id);

CREATE TABLE IF NOT EXISTS public_officials (
  id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL REFERENCES people(id),
  full_name_raw TEXT NOT NULL,
  role_title TEXT NOT NULL,
  role_category TEXT NOT NULL,         -- alto_cargo | directivo_publico | electo | eventual | libre_designacion | cargo_administracion
  organism_id TEXT REFERENCES public_organisms(id),
  territory_id TEXT REFERENCES territories(id),
  start_date TEXT,
  end_date TEXT,
  is_active INTEGER NOT NULL DEFAULT 1,
  annual_remuneration REAL,
  post_cessation_activity TEXT,
  boe_event_id TEXT REFERENCES boe_events(id),
  source_url TEXT,
  source_id TEXT NOT NULL REFERENCES sources(id),
  ingestion_run_id TEXT NOT NULL REFERENCES ingestion_runs(id)
);
CREATE INDEX IF NOT EXISTS idx_officials_person ON public_officials(person_id);
CREATE INDEX IF NOT EXISTS idx_officials_org ON public_officials(organism_id);

-- 5. Direct vs Inferred Weak Links Graph
CREATE TABLE IF NOT EXISTS entity_links (
  id TEXT PRIMARY KEY,
  src_type TEXT NOT NULL,              -- organism | company | person | contract | subsidy | territory | boe_event
  src_id TEXT NOT NULL,
  dst_type TEXT NOT NULL,
  dst_id TEXT NOT NULL,
  link_kind TEXT NOT NULL CHECK (link_kind IN ('direct', 'inferred_weak')),
  relation_code TEXT NOT NULL,
  confidence REAL NOT NULL CHECK (confidence > 0.0 AND confidence <= 1.0),
  hop_count INTEGER NOT NULL DEFAULT 1,
  path_json TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  created_by TEXT NOT NULL,            -- etl | weak_link_engine | agent_script:<id>
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_links_src ON entity_links(src_type, src_id, link_kind);
CREATE INDEX IF NOT EXISTS idx_links_dst ON entity_links(dst_type, dst_id, link_kind);

-- 6. Agentic Analysis, Alerts & Internet Investigation
CREATE TABLE IF NOT EXISTS agent_runs (
  id TEXT PRIMARY KEY,
  trigger TEXT NOT NULL,               -- manual | scheduled | cli
  prompt TEXT,
  status TEXT NOT NULL,                -- running | success | failed
  started_at TEXT NOT NULL,
  finished_at TEXT,
  scripts_generated INTEGER NOT NULL DEFAULT 0,
  scripts_succeeded INTEGER NOT NULL DEFAULT 0,
  scripts_failed INTEGER NOT NULL DEFAULT 0,
  alerts_emitted INTEGER NOT NULL DEFAULT 0,
  error_message TEXT
);

CREATE TABLE IF NOT EXISTS agent_scripts (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  hypothesis TEXT NOT NULL,
  language TEXT NOT NULL CHECK (language IN ('python', 'sql')),
  code TEXT NOT NULL,
  ast_verified INTEGER NOT NULL DEFAULT 0,
  generator TEXT NOT NULL,
  exit_code INTEGER,
  duration_ms INTEGER,
  stdout_excerpt TEXT,
  stderr_excerpt TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS investigation_alerts (
  id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
  script_id TEXT NOT NULL REFERENCES agent_scripts(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  pattern_type TEXT NOT NULL,
  severity TEXT NOT NULL CHECK (severity IN ('low', 'medium', 'high', 'critical')),
  status TEXT NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'investigated', 'confirmed', 'dismissed')),
  summary TEXT NOT NULL,
  reasoning TEXT NOT NULL,
  query_or_script_ref TEXT NOT NULL,
  metrics_json TEXT NOT NULL,
  confidence REAL NOT NULL,
  web_investigation_summary TEXT,
  created_at TEXT NOT NULL,
  investigated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts_severity_status ON investigation_alerts(severity, status);

CREATE TABLE IF NOT EXISTS alert_evidence_records (
  id TEXT PRIMARY KEY,
  alert_id TEXT NOT NULL REFERENCES investigation_alerts(id) ON DELETE CASCADE,
  record_table TEXT NOT NULL CHECK (record_table IN (
    'public_organisms', 'companies', 'people', 'contracts',
    'tender_documents', 'subsidies', 'boe_events', 'company_roles',
    'electoral_candidacies', 'public_officials', 'territories', 'entity_links'
  )),
  record_id TEXT NOT NULL,
  entity_type TEXT,
  entity_id TEXT,
  role_in_alert TEXT NOT NULL,
  snapshot_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alert_evidence_alert ON alert_evidence_records(alert_id);
CREATE INDEX IF NOT EXISTS idx_alert_evidence_record ON alert_evidence_records(record_table, record_id);

CREATE TABLE IF NOT EXISTS alert_web_sources (
  id TEXT PRIMARY KEY,
  alert_id TEXT NOT NULL REFERENCES investigation_alerts(id) ON DELETE CASCADE,
  query_used TEXT NOT NULL,
  url TEXT NOT NULL,
  resolved_url TEXT,
  domain TEXT NOT NULL,
  title TEXT NOT NULL,
  snippet TEXT NOT NULL,
  http_status INTEGER NOT NULL,
  content_sha256 TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  relevance_score REAL NOT NULL,
  source_kind TEXT NOT NULL            -- official_registry | gazette | news | corporate | web
);
CREATE INDEX IF NOT EXISTS idx_alert_web_alert ON alert_web_sources(alert_id);

-- 7. Single-User Local Scheduler
CREATE TABLE IF NOT EXISTS scheduled_jobs (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  job_type TEXT NOT NULL CHECK (job_type IN ('ingest_and_link', 'agent_sweep', 'investigate_pending_alerts')),
  interval_minutes INTEGER NOT NULL,
  config_json TEXT NOT NULL,
  enabled INTEGER NOT NULL DEFAULT 1,
  last_run_at TEXT,
  next_run_at TEXT,
  last_status TEXT
);

-- 8. Unified FTS5 Search Index
CREATE VIRTUAL TABLE IF NOT EXISTS investigation_fts USING fts5(
  entity_kind,
  entity_id,
  title,
  subtitle,
  body,
  tokenize='unicode61 remove_diacritics 2'
);
