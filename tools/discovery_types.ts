/** Types shared by the discovery modules: SearchProfile, discovered jobs, run statistics and the store interface. */
import { type PipelineOptions, type PipelineSourceStatus, type SourceRunResult } from "./job_pipeline"
import { type SourceRunDetail } from "./job_pipeline"
import type { SourceSelectionDiagnostic } from "./source_capabilities"
import { type AvailabilityValidation, type NormalizedJob, type ValidationStats } from "./job_availability_validator"
import { type EnrichmentStats } from "./job_detail_enrichment"
import { type JsonJobHistoryStore } from "./job_history"
import type { HistoricalJob } from "./job_history"
import { type AtsIngestionOptions, type AtsIngestionStats, type AtsFetchResult } from "./ats_job_ingestor"
import { type CandidateTraceRecord } from "./discovery_candidate_tracing"

export type DiscoveryMode = "targeted" | "broad"
export type DescriptionKind = "full" | "snippet" | "missing"
export type AssociationOutcome = "new" | "rediscovered" | "suppressed" | "expired" | "validation_failed" | "unknown"

export interface SearchProfileDefinition {
  target_titles?: string[]
  targetTitles?: string[]
  target_terms?: string[]
  targetTerms?: string[]
  target_adjacent_terms?: string[]
  role_families?: string[]
  roleFamilies?: string[]
  industries_or_domains?: string[]
  industriesOrDomains?: string[]
  locations?: string[]
  allowed_regions?: string[]
  allowed_countries?: string[]
  excluded_regions?: string[]
  excluded_countries?: string[]
  work_models?: string[]
  workModels?: string[]
  language_constraints?: Array<{ language?: string; required?: boolean }>
  languageConstraints?: Array<{ language?: string; required?: boolean }>
  accepted_languages?: string[]
  accepted_employment_types?: string[]
  excluded_employment_types?: string[]
  employment_types?: string[]
  target_seniority?: string[]
  accepted_seniority?: string[]
  excluded_seniority?: string[]
  remote_only?: boolean
  english_only?: boolean
  positive_concepts?: string[]
  positiveConcepts?: string[]
  excluded_title_patterns?: string[]
  excluded_titles?: string[]
  excluded_terms?: string[]
  excludedTitles?: string[]
  excluded_concepts?: string[]
  excludedConcepts?: string[]
  [key: string]: unknown
}

export interface SearchProfileRecord {
  id: number
  user_id: string
  name: string
  definition: SearchProfileDefinition
  min_fit_score: number
  is_active: boolean
  created_at?: string
  updated_at?: string
}

export interface DiscoveredJob {
  source: string
  sourceJobId: string | null
  sourceUrl: string | null
  applicationUrl: string | null
  company: string
  title: string
  location: string | null
  remoteScope: string | null
  employmentType: string | null
  description: string | null
  descriptionKind: DescriptionKind
  postedAt: string | null
  raw: NormalizedJob
  validation?: AvailabilityValidation
  metadataIssues?: string[]
}

export interface DiscoveryStats {
  source_count: number
  raw_discovered: number
  normalized: number
  new_jobs: number
  existing_jobs: number
  suppressed: number
  expired: number
  validation_failed: number
  unknown: number
  validation_skipped: number
  early_unrelated_exclusions: number
  early_preference_exclusions: number
  filtered_irrelevant: number
  filtered_ineligible: number
  preference_mismatches_retained: number
  eligibility_unclear_retained: number
  target_matches: number
  target_adjacent: number
  unrelated: number
  excluded: number
  location_ineligible: number
  location_unclear: number
  language_ineligible: number
  language_unclear: number
  employment_type_ineligible: number
  employment_type_unclear: number
  seniority_ineligible: number
  metadata_unresolved?: number
  target_adjacent_sent_for_evidence: number
  location_unclear_sent_for_evidence: number
  liveness_failures: number
  jd_hydration_successes: number
  jd_hydration_failures: number
  jd_hydration?: EnrichmentStats
  jd_hydration_summary?: string
  role_resolved_after_jd: number
  location_resolved_after_jd: number
  final_actionable: number
  fit_ready: number
  active_actionable: number
  fit_calls: number
  cache_hits: number
  ats_boards_considered: number
  ats_boards_crawled: number
  ats_boards_success: number
  ats_boards_empty: number
  ats_boards_partial: number
  ats_boards_failed: number
  ats_boards_rate_limited: number
  ats_boards_skipped: number
  ats_boards_deferred_budget: number
  ats_rotation_slot?: number | null
  ats_selected_boards?: string[]
  ats_boards_invalid_mapping: number
  ats_jobs_raw: number
  ats_jobs_unique: number
  ats_jobs_relevant: number
  ats_jobs_retained: number
  ats_jobs_actionable: number
  ats_jobs_preference_mismatch: number
  ats_jobs_unclear: number
  ats_historical_jobs_closed: number
  ats_registry_source?: "local" | "supabase" | "unavailable"
  ats_registry_warning?: string
  ats_job_rows_closed: number
  portal_candidates: number
  combined_unique_candidates: number
  validation_network_checks: number
  timings_ms: Record<string, number>
  ats_provider_counts: Record<string, number>
  physical_identity_mode: "canonical" | "legacy_compatibility" | "unknown"
  errors: Array<{ source: string; message: string; category?: PipelineSourceStatus }>
  provider_selection?: SourceSelectionDiagnostic[]
  candidate_traces?: {
    enabled: boolean
    attempted: number
    persisted: number
    raw_candidate_observations?: number
    unique_source_candidates?: number
    unique_physical_jobs?: number
    persisted_source_observations?: number
    omitted_by_cap: number
    persistence_failures: number
    retention_pruned: number
    retention_failures: number
    retention_days: number
    write?: CandidateTraceWriteStats
    by_source?: Record<string, number>
    by_reason?: Record<string, number>
    acquisition_sources?: Array<{ source: string; status: string; jobs_returned: number }>
  }
}

export type CandidateTraceWriteFailureKind =
  | "http_4xx"
  | "http_5xx"
  | "http_unexpected"
  | "request_timeout"
  | "network_error"
  | "unsupported_store"
  | "store_error"
  | "budget_exhausted"
  | null

export interface CandidateTraceWriteStats {
  selected_for_persistence: number
  batches_prepared: number
  batches_attempted: number
  batches_succeeded: number
  batches_failed: number
  batches_not_attempted: number
  records_persisted: number
  records_failed_write: number
  records_outcome_unknown: number
  records_not_attempted: number
  records_skipped_after_failure: number
  records_skipped_due_budget: number
  write_budget_exhausted: boolean
  write_duration_ms: number
  write_failure_kind: CandidateTraceWriteFailureKind
  write_http_status?: number
  write_error_code?: string
}

export interface CandidateTracePersistenceResult {
  /** Legacy alias: records not confirmed persisted, including ambiguous and unattempted rows. */
  failures: number
  /** Legacy count: records in batches receiving successful HTTP responses. */
  persisted: number
  diagnostics?: CandidateTraceWriteStats
}

export function emptyCandidateTraceWriteStats(selected = 0): CandidateTraceWriteStats {
  return {
    selected_for_persistence: selected,
    batches_prepared: 0,
    batches_attempted: 0,
    batches_succeeded: 0,
    batches_failed: 0,
    batches_not_attempted: 0,
    records_persisted: 0,
    records_failed_write: 0,
    records_outcome_unknown: 0,
    records_not_attempted: 0,
    records_skipped_after_failure: 0,
    records_skipped_due_budget: 0,
    write_budget_exhausted: false,
    write_duration_ms: 0,
    write_failure_kind: null,
  }
}

export interface DiscoveryRunResult {
  runId: number | string
  profile: SearchProfileRecord
  mode: DiscoveryMode
  queries: string[]
  stats: DiscoveryStats
  jobs: DiscoveredJob[]
  sourceDetails: DiscoverySourceDetail[]
  sourceSelection: SourceSelectionDiagnostic[]
  processedJobIds: Array<number | string>
  processedAt: string
}

export type DiscoverySourceDetail = Omit<SourceRunDetail, "normalizedJobs" | "finalActionableJobs"> & {
  target_matches: number
  target_adjacent: number
  final_actionable: number
}

export interface DiscoveryStore {
  getActiveSearchProfile(userId: string): Promise<SearchProfileRecord>
  createSearchRun(input: { profile: SearchProfileRecord; mode: DiscoveryMode; startedAt: string }): Promise<number | string>
  loadJobs(): Promise<Array<Record<string, unknown>>>
  isSuppressed(input: { userId: string; job: DiscoveredJob; jobId?: number | string }): Promise<boolean>
  upsertJob(input: { job: DiscoveredJob; existing: Record<string, unknown> | undefined; now: string; context?: Record<string, unknown> }): Promise<{ id: number | string | null; created: boolean; availabilityStatus?: string; identityConflict?: boolean; physicalIdentityMode?: "canonical" | "legacy_compatibility" }>
  associateRunJob(input: { runId: number | string; jobId: number | string; outcome: AssociationOutcome; context: Record<string, unknown> }): Promise<void>
  associateRunJobs?(inputs: Array<{ runId: number | string; jobId: number | string; outcome: AssociationOutcome; context: Record<string, unknown> }>): Promise<void>
  persistCandidateTraces?(records: CandidateTraceRecord[]): Promise<CandidateTracePersistenceResult>
  pruneCandidateTraces?(retentionDays: number, limit: number): Promise<number>
  finishSearchRun(input: { runId: number | string; status: "completed" | "partial" | "failed"; finishedAt: string; stats: DiscoveryStats; errorMessage?: string }): Promise<void>
  closeAtsJobs?(jobs: HistoricalJob[]): Promise<{ closed: number; errors: string[] }>
}

export interface GenericDiscoveryOptions {
  mode: DiscoveryMode
  profile?: SearchProfileRecord
  userId?: string
  sourceNames?: string[]
  sourceRunners?: Array<(options: PipelineOptions) => Promise<SourceRunResult>>
  validator?: (jobs: NormalizedJob[]) => Promise<{ all: NormalizedJob[]; results: NormalizedJob[]; stats?: Pick<ValidationStats, "cacheHits" | "networkValidations"> }>
  enricher?: (jobs: NormalizedJob[]) => Promise<{ jobs: NormalizedJob[]; stats: EnrichmentStats }>
  store?: DiscoveryStore
  now?: Date
  dryRun?: boolean
  limit?: number
  candidateTracing?: boolean
  candidateTraceLimit?: number
  atsRunner?: (options: AtsIngestionOptions) => Promise<{ stats: AtsIngestionStats; results: AtsFetchResult[]; jobs: NormalizedJob[]; history?: JsonJobHistoryStore; registrySource?: "local" | "supabase"; registryWarning?: string }>
  atsRegistryPath?: string
  atsRegistrySource?: "auto" | "local" | "supabase"
  atsRotationSlot?: number
  atsHistoryPath?: string
  atsBoardBudget?: number
}
