/**
 * Profession-neutral SearchProfile-driven discovery and ingestion.
 *
 * This layer intentionally stops after acquisition, lifecycle validation,
 * suppression, and persistence. Matching, requirement extraction, and Fit
 * scoring belong to a later milestone.
 */

import { randomUUID } from "node:crypto"
import { makeCliSourceRunner, type SourceRunResult } from "./job_pipeline"
import { diagnoseSourceSelection } from "./job_pipeline"
import { type NormalizedJob } from "./job_availability_validator"
import { formatEnrichmentSummary } from "./job_detail_enrichment"
import { classifyWorkModel } from "./work_model"
import { sourceObservationFor, storageObservation } from "./job_identity"
import { DEFAULT_REGISTRY_PATH } from "./company_registry"
import { DEFAULT_JOB_HISTORY_PATH, type JsonJobHistoryStore } from "./job_history"
import { runAtsJobIngestion, type AtsIngestionStats, type AtsFetchResult } from "./ats_job_ingestor"
import { appendTraceEvent, candidateTracingEnabled, capCandidateTraces, createCandidateTrace, sanitizeTraceUrl, traceCleanupBatchSize, traceCandidateLimit, traceRetentionDays, traceSummary, type CandidateTraceRecord } from "./discovery_candidate_tracing"
import { type AssociationOutcome, type DiscoveredJob, type DiscoveryRunResult, type DiscoveryStats, type GenericDiscoveryOptions, emptyCandidateTraceWriteStats } from "./discovery_types"
import { acquisitionQueries, buildSearchQueries, consolidateRunJobObservationContexts, discoveryKey, mapWithConcurrency, mergeDiscoveredJobs, normalizeDiscoveredJob, queryGroupsForMatches, text, unique, values, weakDuplicateBucketKey, weakDuplicateCandidates } from "./discovery_normalize"
import { configuredDashboardAtsBoardBudget } from "./discovery_config"
import { classifyTargetRole, evaluateFinalJobEligibility } from "./discovery_eligibility"
import { verifyAndHydrateDiscoveredJobs } from "./discovery_evidence"
import { SupabaseDiscoveryStore, createSupabaseDiscoveryStoreFromEnv, discoveryFailureMessage, markSearchRunFailed } from "./discovery_supabase_store"
export type { AssociationOutcome, CandidateTracePersistenceResult, CandidateTraceWriteFailureKind, CandidateTraceWriteStats, DescriptionKind, DiscoveredJob, DiscoveryMode, DiscoveryRunResult, DiscoverySourceDetail, DiscoveryStats, DiscoveryStore, GenericDiscoveryOptions, SearchProfileDefinition, SearchProfileRecord } from "./discovery_types"
export { buildSearchQueries, consolidateRunJobObservationContexts, discoveryKey, mergeDiscoveredJobs, mergePersistedJobPayload, normalizeDiscoveredJob, queryGroupsForMatches } from "./discovery_normalize"
export { DEFAULT_DASHBOARD_ATS_BOARD_BUDGET, DEFAULT_JD_ENRICHMENT_BUDGET, MAX_JD_ENRICHMENT_BUDGET, configuredDashboardAtsBoardBudget, configuredJdEnrichmentBudget } from "./discovery_config"
export { classifyEmploymentType, classifyLanguageEligibility, classifyLocationEligibility, classifySeniority, classifyTargetRole, classifyTargetRoleAfterDescription, detectedEmploymentTypes, evaluateFinalJobEligibility, passesSearchProfile } from "./discovery_eligibility"
export type { FinalJobEligibility, LocationEligibility, RoleEligibility } from "./discovery_eligibility"
export { evidenceValidationOptions, verifyAndHydrateDiscoveredJobs } from "./discovery_evidence"
export type { EvidenceGatheringResult } from "./discovery_evidence"
export { SupabaseDiscoveryStore, createSupabaseDiscoveryStoreFromEnv } from "./discovery_supabase_store"

export async function runGenericDiscovery(options: GenericDiscoveryOptions): Promise<DiscoveryRunResult> {
  const pipelineStartedAt = performance.now()
  const timings: Record<string, number> = {}
  const recordTiming = (name: string, startedAt: number) => {
    timings[name] = Math.max(0, Math.round(performance.now() - startedAt))
  }
  const now = options.now ?? new Date()
  const tracingEnabled = options.candidateTracing ?? candidateTracingEnabled()
  const store = options.store
  const userId = options.userId?.trim() || process.env.PAIRROLE_USER_ID?.trim()
  const profile = options.profile ?? (store
    ? await store.getActiveSearchProfile(userId || (() => { throw new Error("userId is required to load a SearchProfile") })())
    : (() => { throw new Error("profile or store is required") })())
  if (userId && profile.user_id !== userId) throw new Error("SearchProfile owner does not match the requested user")
  if (store instanceof SupabaseDiscoveryStore && !options.dryRun) {
    await store.detectPhysicalIdentityMode(profile.user_id)
  }
  const queries = buildSearchQueries(profile, options.mode)
  const targetedQueries = buildSearchQueries(profile, "targeted")
  if (!queries.length) throw new Error("SearchProfile contains no usable discovery terms")
  const sourceSelection = await diagnoseSourceSelection(".agents/skills", profile)
  const eligibleSources = sourceSelection.filter((item) => item.selected).map((item) => item.provider)
  const sourceNames = options.sourceNames
    ? eligibleSources.filter((source) => options.sourceNames!.includes(source))
    : eligibleSources
  const runners = options.sourceRunners ?? sourceNames.map((source) => makeCliSourceRunner(source))
  const startedAt = now.toISOString()
  const runId = store && !options.dryRun ? await store.createSearchRun({ profile, mode: options.mode, startedAt }) : `dry-run-${randomUUID()}`
  recordTiming("profile_and_source_setup_ms", pipelineStartedAt)
  const definition = profile.definition ?? {}
  const constraints = definition.eligibility_constraints
  const configuredScope = constraints && typeof constraints === "object" ? String((constraints as Record<string, unknown>).remote_scope ?? "") : ""
  const locations = unique([
    ...values(definition, "locations", "locations"),
    ...values(definition, "allowed_regions", "allowed_regions"),
    ...values(definition, "allowed_countries", "allowed_countries"),
    ...configuredScope.split(/[\/,]+/),
  ])
  const workModels = values(definition, "work_models", "workModels")
  if (definition.remote_only === true && !workModels.includes("remote")) workModels.push("remote")
  const portalStartedAt = performance.now()
  const sourceResults = await Promise.all(runners.map(async (runner, index) => {
    try {
      return await runner({
        discoveryQueries: queries,
        discoveryPriorityQueries: targetedQueries,
        searchProfile: profile,
        discoveryLocations: locations,
        discoveryWorkModels: workModels,
        limit: options.limit,
        now,
      })
    } catch (error) {
      const source = sourceNames[index] ?? `source-${index + 1}`
      return {
        detail: {
          name: source,
          attempted: true,
          success: false,
          status: "failed" as const,
          errorCategory: "failed" as const,
          error: error instanceof Error ? error.message : String(error),
          runtimeMs: 0,
          jobsReturned: 0,
          normalizedJobs: 0,
          expiredJobs: 0,
          validationFailures: 0,
          uniqueJobs: 0,
          duplicateJobs: 0,
          finalActionableJobs: 0,
        },
        jobs: [],
      }
    }
  }))
  recordTiming("portal_sources_ms", portalStartedAt)
  const errors = sourceResults.flatMap((result) => result.detail.error ? [{
    source: result.detail.name,
    message: result.detail.error,
    ...(result.detail.errorCategory ? { category: result.detail.errorCategory } : {}),
  }] : [])
  let atsResult: { stats: AtsIngestionStats; results: AtsFetchResult[]; jobs: NormalizedJob[]; history?: JsonJobHistoryStore; registrySource?: "local" | "supabase"; registryWarning?: string } | null = null
  const shouldEnumerateAts = Boolean(options.atsRunner || store instanceof SupabaseDiscoveryStore)
  if (shouldEnumerateAts) {
    try {
      const atsStartedAt = performance.now()
      const atsRunner = options.atsRunner ?? runAtsJobIngestion
      atsResult = await atsRunner({
        registryPath: options.atsRegistryPath ?? DEFAULT_REGISTRY_PATH,
        registrySource: options.atsRegistrySource,
        rotationSlot: options.atsRotationSlot,
        historyPath: options.atsHistoryPath ?? DEFAULT_JOB_HISTORY_PATH,
        boardBudget: options.atsBoardBudget ?? configuredDashboardAtsBoardBudget(),
        deferSuccessfulFreshness: Boolean(store && !options.dryRun),
        dryRun: options.dryRun,
        noHistory: options.dryRun,
        now,
      })
      recordTiming("ats_ingestion_ms", atsStartedAt)
    } catch (error) {
      errors.push({ source: "ats-registry", message: error instanceof Error ? error.message : String(error) })
      if (!timings.ats_ingestion_ms) timings.ats_ingestion_ms = 0
    }
  }
  if (atsResult?.registryWarning) errors.push({ source: "ats-registry", message: atsResult.registryWarning })
  errors.push(...(atsResult?.stats.errors ?? [])
    .filter((item) => item.companyId === "history")
    .map((item) => ({ source: "ats-history", message: item.error })))
  const atsSourceResults: SourceRunResult[] = (atsResult?.results ?? []).map((result) => ({
    detail: {
      name: `ats:${result.provider}:${result.identifier}`,
      attempted: true,
      success: result.success,
      status: result.boardStatus === "rate_limited" ? "rate_limited"
        : result.boardStatus === "invalid_mapping" ? "validation_failure"
          : result.boardStatus === "partial" ? "partial"
            : result.boardStatus === "empty" ? "zero_results"
          : result.success ? "success" : "provider_error",
      errorCategory: !result.success ? (result.boardStatus === "rate_limited" ? "rate_limited" : "provider_error") : undefined,
      error: result.error ?? (result.boardStatus === "partial" ? "Board pagination budget reached; snapshot is incomplete." : undefined),
      runtimeMs: 0,
      jobsReturned: result.allJobs.length,
      normalizedJobs: result.jobs.length,
      expiredJobs: 0,
      validationFailures: result.boardStatus === "invalid_mapping" ? 1 : 0,
      uniqueJobs: result.jobs.length,
      duplicateJobs: Math.max(0, result.allJobs.length - result.jobs.length),
      finalActionableJobs: 0,
    },
    jobs: result.jobs,
  }))
  const allSourceResults = [...sourceResults, ...atsSourceResults]
  const atsBoardContextByKey = new Map<string, Record<string, unknown>>()
  if (tracingEnabled) {
    for (const result of atsResult?.results ?? []) {
      for (const raw of result.allJobs) {
        const normalizedJob = normalizeDiscoveredJob(raw, `ats:${result.provider}:${result.identifier}`)
        if (!normalizedJob) continue
        atsBoardContextByKey.set(discoveryKey(normalizedJob), {
          ats_snapshot_complete: result.snapshotComplete,
          ats_board_status: result.boardStatus,
          ...(Number.isSafeInteger(result.httpStatus) ? { ats_http_status: result.httpStatus } : {}),
        })
      }
    }
  }
  const traceByDiscoveryKey = new Map<string, CandidateTraceRecord>()
  const traceLimit = options.candidateTraceLimit ?? traceCandidateLimit()
  let traceRecordsSeen = 0
  let traceCollectionOmitted = 0
  if (tracingEnabled) {
    for (const result of allSourceResults) {
      for (const raw of result.jobs) {
        const normalizedJob = normalizeDiscoveredJob(raw, result.detail.name)
        if (!normalizedJob) continue
        const key = discoveryKey(normalizedJob)
        const trace = createCandidateTrace(
          raw,
          result.detail.name,
          runId,
          startedAt,
          atsBoardContextByKey.get(key) ?? {},
        )
        const acquisitionCode = result.detail.status === "rate_limited" ? "SOURCE_RATE_LIMITED"
          : result.detail.status === "timeout" ? "SOURCE_TIMEOUT"
            : result.detail.status === "partial" ? "SOURCE_PARTIAL"
              : result.detail.success ? "SOURCE_SUCCESS" : "SOURCE_FAILED"
        let withAcquisition = appendTraceEvent(trace, {
          stage: "acquisition",
          decision: result.detail.success ? "passed" : result.detail.jobsReturned ? "unknown" : "failed",
          reasonCode: acquisitionCode,
          evidenceStatus: result.detail.success ? "present" : "partial",
        })
        const missingRequired = !text(raw.title) || !text(raw.company)
        withAcquisition = appendTraceEvent(withAcquisition, {
          stage: "parsing",
          decision: missingRequired ? "unknown" : "passed",
          reasonCode: missingRequired ? "MISSING_REQUIRED_FIELD" : "PARSE_SUCCESS",
          evidenceStatus: missingRequired ? "partial" : "present",
        })
        const rawUrl = raw.sourceUrl ?? raw.canonicalUrl ?? raw.url ?? raw.applicationUrl ?? raw.applyUrl
        if (typeof rawUrl === "string" && rawUrl.trim() && !sanitizeTraceUrl(rawUrl)) {
          withAcquisition = appendTraceEvent(withAcquisition, {
            stage: "parsing",
            decision: "unknown",
            reasonCode: "INVALID_JOB_URL",
            evidenceStatus: "conflicting",
          })
        }
        const sourceIdPresent = raw.sourceType === "ats"
          ? Boolean((raw.ats as Record<string, unknown> | undefined)?.requisitionId)
          : Boolean(raw.sourceJobId ?? raw.id)
        if (!sourceIdPresent && !sanitizeTraceUrl(rawUrl)) {
          withAcquisition = appendTraceEvent(withAcquisition, {
            stage: "identity",
            decision: "unknown",
            reasonCode: "IDENTITY_UNRESOLVED",
            evidenceStatus: "missing",
          })
        }
        const initialRole = classifyTargetRole(normalizedJob.title, profile)
        const initialEligibility = evaluateFinalJobEligibility(normalizedJob, profile)
        const initialPreferenceStates = [initialEligibility.location, initialEligibility.language, initialEligibility.employmentType, initialEligibility.seniority]
        const initialRejected = initialRole === "unrelated" || initialRole === "excluded" || initialPreferenceStates.includes("ineligible")
        const initialUnknown = initialRole === "unclear" || initialPreferenceStates.includes("unclear")
        withAcquisition = {
          ...withAcquisition,
          metadata: { ...withAcquisition.metadata, trace_selection_priority: initialRejected ? 0 : initialUnknown ? 1 : 2 },
        }
        if (!traceByDiscoveryKey.has(key)) traceByDiscoveryKey.set(key, withAcquisition)
        else {
          traceByDiscoveryKey.set(key, appendTraceEvent(traceByDiscoveryKey.get(key)!, {
            stage: "identity",
            decision: "merged",
            reasonCode: "DUPLICATE_SOURCE_OBSERVATION",
            evidenceStatus: "present",
          }))
        }
        if (!traceByDiscoveryKey.has(key)) continue
        if (traceByDiscoveryKey.get(key) === withAcquisition) traceRecordsSeen += 1
        if (traceByDiscoveryKey.size > traceLimit + 256) {
          const capped = capCandidateTraces([...traceByDiscoveryKey.values()], traceLimit)
          traceCollectionOmitted += capped.omitted
          const selectedIdentities = new Set(capped.records.map((record) => record.candidate_identity))
          for (const [candidateKey, record] of traceByDiscoveryKey) {
            if (!selectedIdentities.has(record.candidate_identity)) traceByDiscoveryKey.delete(candidateKey)
          }
        }
      }
    }
  }
  const rawCount = allSourceResults.reduce((sum, result) => sum + result.jobs.length, 0)
  errors.push(...atsSourceResults.flatMap((result) => result.detail.error ? [{ source: result.detail.name, message: result.detail.error }] : []))
  const evidenceStartedAt = performance.now()
  const normalizedJobs = mergeDiscoveredJobs(allSourceResults.flatMap((result) => result.jobs.flatMap((job) => normalizeDiscoveredJob(job, result.detail.name) ?? [])))
  const evidence = await verifyAndHydrateDiscoveredJobs(normalizedJobs, profile, {
    now,
    validator: options.validator,
    enricher: options.enricher,
    traceCandidates: tracingEnabled,
    traceCandidateKeys: tracingEnabled ? new Set(traceByDiscoveryKey.keys()) : undefined,
  })
  const jobs = evidence.jobs
  const initialRoleClassifications = evidence.initialRoleClassifications
  const roleClassifications = evidence.roleClassifications
  if (tracingEnabled) {
    for (const [key, events] of evidence.candidateEvents) {
      let trace = traceByDiscoveryKey.get(key)
      if (!trace) continue
      for (const event of events) trace = appendTraceEvent(trace, event)
      traceByDiscoveryKey.set(key, trace)
    }
    for (const [key, facts] of evidence.candidateFacts) {
      const trace = traceByDiscoveryKey.get(key)
      if (trace) traceByDiscoveryKey.set(key, { ...trace, metadata: { ...trace.metadata, ...facts } })
    }
  }
  let filteredIrrelevant = 0
  const persistableJobs = jobs.filter((job) => {
    const role = roleClassifications.get(discoveryKey(job)) ?? "unclear"
    const initialRole = initialRoleClassifications.get(discoveryKey(job))
    if (role !== "target_match" && role !== "target_adjacent" && !(role === "unclear" && initialRole === "target_adjacent")) {
      filteredIrrelevant += 1
      return false
    }
    return true
  })
  if (tracingEnabled) {
    const persistableKeys = new Set(persistableJobs.map(discoveryKey))
    for (const job of jobs) {
      const key = discoveryKey(job)
      if (persistableKeys.has(key)) continue
      const role = roleClassifications.get(key) ?? "unclear"
      const trace = traceByDiscoveryKey.get(key)
      if (trace) traceByDiscoveryKey.set(key, {
        ...appendTraceEvent(trace, {
          stage: "persistence",
          decision: role === "unrelated" || role === "excluded" ? "rejected" : "unknown",
          reasonCode: role === "excluded" ? "ROLE_EXCLUDED" : role === "unrelated" ? "ROLE_UNRELATED" : "ROLE_UNCERTAIN",
          evidenceStatus: role === "unclear" ? "missing" : "present",
        }),
        final_outcome: role === "excluded" ? "rejected_role_exclusion" : role === "unrelated" ? "rejected_unrelated_role" : "not_persisted_role_uncertain",
      })
    }
    for (const job of persistableJobs) {
      const key = discoveryKey(job)
      const trace = traceByDiscoveryKey.get(key)
      if (trace) traceByDiscoveryKey.set(key, { ...trace, final_outcome: "awaiting_identity_resolution" })
    }
  }
  recordTiming("normalization_validation_and_hydration_ms", evidenceStartedAt)
  timings.validation_ms = evidence.stats.validationMs
  timings.jd_hydration_ms = evidence.stats.hydrationMs
  timings.pre_evidence_screening_ms = evidence.stats.screeningMs
  timings.final_eligibility_classification_ms = evidence.stats.classificationMs
  const stats: DiscoveryStats = {
    source_count: allSourceResults.length,
    raw_discovered: rawCount,
    normalized: normalizedJobs.length,
    new_jobs: 0,
    existing_jobs: 0,
    suppressed: 0,
    expired: jobs.filter((job) => job.validation?.status === "expired").length,
    validation_failed: jobs.filter((job) => job.validation?.status === "validation_failed").length,
    unknown: jobs.filter((job) => job.validation?.status === "uncertain").length,
    validation_skipped: jobs.filter((job) => !job.validation).length,
    early_unrelated_exclusions: evidence.stats.earlyUnrelatedExclusions,
    early_preference_exclusions: evidence.stats.earlyPreferenceExclusions,
    filtered_irrelevant: filteredIrrelevant,
    filtered_ineligible: 0,
    preference_mismatches_retained: 0,
    eligibility_unclear_retained: 0,
    target_matches: evidence.stats.targetMatches,
    target_adjacent: evidence.stats.targetAdjacent,
    unrelated: evidence.stats.unrelated,
    excluded: evidence.stats.excluded,
    location_ineligible: evidence.stats.locationIneligible,
    location_unclear: evidence.stats.locationUnclear,
    language_ineligible: evidence.stats.languageIneligible,
    language_unclear: evidence.stats.languageUnclear,
    employment_type_ineligible: evidence.stats.employmentTypeIneligible,
    employment_type_unclear: evidence.stats.employmentTypeUnclear,
    seniority_ineligible: evidence.stats.seniorityIneligible,
    metadata_unresolved: evidence.stats.metadataUnresolved,
    target_adjacent_sent_for_evidence: evidence.stats.targetAdjacentSentForEvidence,
    location_unclear_sent_for_evidence: evidence.stats.locationUnclearSentForEvidence,
    liveness_failures: evidence.stats.livenessFailures,
    jd_hydration_successes: evidence.stats.jdHydrationSuccesses,
    jd_hydration_failures: evidence.stats.jdHydrationFailures,
    jd_hydration: evidence.stats.jdHydration,
    jd_hydration_summary: formatEnrichmentSummary(evidence.stats.jdHydration),
    role_resolved_after_jd: evidence.stats.roleResolvedAfterJd,
    location_resolved_after_jd: evidence.stats.locationResolvedAfterJd,
    final_actionable: 0,
    fit_ready: 0,
    active_actionable: 0,
    fit_calls: 0,
    cache_hits: evidence.stats.validationCacheHits,
    ats_boards_considered: atsResult?.stats.boardsConsidered ?? 0,
    ats_boards_crawled: atsResult?.stats.boardsCrawled ?? 0,
    ats_boards_success: atsResult?.stats.successfulBoards ?? 0,
    ats_boards_empty: atsResult?.stats.emptyBoards ?? 0,
    ats_boards_partial: atsResult?.stats.partialBoards ?? 0,
    ats_boards_failed: atsResult?.stats.failedBoards ?? 0,
    ats_boards_rate_limited: atsResult?.stats.rateLimitedBoards ?? 0,
    ats_boards_skipped: atsResult?.stats.boardsSkippedFresh ?? 0,
    ats_boards_deferred_budget: atsResult?.stats.boardsDeferredBudget ?? 0,
    ats_rotation_slot: atsResult?.stats.rotationSlot ?? null,
    ats_selected_boards: atsResult?.stats.selectedBoardIds ?? [],
    ats_boards_invalid_mapping: atsResult?.stats.invalidMappings ?? 0,
    ats_jobs_raw: atsResult?.stats.totalJobsFetched ?? 0,
    ats_jobs_unique: atsResult?.jobs.length ?? 0,
    ats_jobs_relevant: 0,
    ats_jobs_retained: 0,
    ats_jobs_actionable: 0,
    ats_jobs_preference_mismatch: 0,
    ats_jobs_unclear: 0,
    ats_historical_jobs_closed: atsResult?.stats.historicalJobsClosed ?? 0,
    ats_registry_source: atsResult?.registrySource ?? (shouldEnumerateAts ? "unavailable" : undefined),
    ats_registry_warning: atsResult?.registryWarning,
    ats_job_rows_closed: 0,
    portal_candidates: sourceResults.reduce((count, result) => count + result.jobs.length, 0),
    combined_unique_candidates: normalizedJobs.length,
    validation_network_checks: evidence.stats.validationNetworkChecks,
    timings_ms: timings,
    ats_provider_counts: atsResult?.stats.providerDistribution ?? {},
    physical_identity_mode: store instanceof SupabaseDiscoveryStore ? store.physicalIdentityMode : "unknown",
    errors,
    provider_selection: sourceSelection,
    candidate_traces: {
      enabled: tracingEnabled,
      attempted: tracingEnabled ? traceRecordsSeen : 0,
      persisted: 0,
      omitted_by_cap: 0,
      persistence_failures: 0,
      retention_pruned: 0,
      retention_failures: 0,
      retention_days: traceRetentionDays(),
      raw_candidate_observations: rawCount,
      ...(tracingEnabled ? traceSummary([...traceByDiscoveryKey.values()]) : {}),
      acquisition_sources: allSourceResults.map(({ detail }) => ({
        source: detail.name,
        status: detail.status,
        jobs_returned: detail.jobsReturned,
      })),
    },
  }
  let candidateTraceFlushAttempted = false
  const flushCandidateTraces = async (persist: boolean): Promise<void> => {
    if (!tracingEnabled || candidateTraceFlushAttempted) return
    candidateTraceFlushAttempted = true
    const records = [...traceByDiscoveryKey.values()]
    const capped = capCandidateTraces(records, options.candidateTraceLimit ?? traceCandidateLimit())
    const summary = traceSummary(records)
    Object.assign(stats.candidate_traces!, summary, {
      attempted: traceRecordsSeen,
      omitted_by_cap: traceCollectionOmitted + capped.omitted,
      persisted: 0,
      persistence_failures: 0,
      retention_pruned: 0,
      retention_failures: 0,
    })
    if (!persist || !store) return
    const persistableTraceRecords = capped.records.map((record) => {
      const metadata = { ...record.metadata }
      delete metadata.trace_selection_priority
      return { ...record, metadata }
    })
    stats.candidate_traces!.write = emptyCandidateTraceWriteStats(persistableTraceRecords.length)
    if (persistableTraceRecords.length) {
      if (!store.persistCandidateTraces) {
        stats.candidate_traces!.persistence_failures = persistableTraceRecords.length
        stats.candidate_traces!.write = {
          ...emptyCandidateTraceWriteStats(persistableTraceRecords.length),
          records_not_attempted: persistableTraceRecords.length,
          records_skipped_after_failure: persistableTraceRecords.length,
          write_failure_kind: "unsupported_store",
        }
        process.stderr.write("[discovery-tracing] Trace persistence is not supported by this store.\n")
      } else {
        try {
          const result = await store.persistCandidateTraces(persistableTraceRecords)
          stats.candidate_traces!.persisted = result.persisted
          stats.candidate_traces!.persistence_failures = result.failures
          stats.candidate_traces!.write = result.diagnostics ?? {
            ...emptyCandidateTraceWriteStats(persistableTraceRecords.length),
            records_persisted: result.persisted,
            records_outcome_unknown: result.failures,
            write_failure_kind: result.failures ? "store_error" : null,
          }
          if (result.failures) process.stderr.write("[discovery-tracing] Some candidate traces could not be stored; discovery continued.\n")
        } catch {
          stats.candidate_traces!.persistence_failures = persistableTraceRecords.length
          stats.candidate_traces!.write = {
            ...emptyCandidateTraceWriteStats(persistableTraceRecords.length),
            records_outcome_unknown: persistableTraceRecords.length,
            write_failure_kind: "store_error",
          }
          process.stderr.write("[discovery-tracing] Candidate trace storage failed; discovery continued.\n")
        }
      }
    }
    if (store.pruneCandidateTraces) {
      try {
        stats.candidate_traces!.retention_pruned = await store.pruneCandidateTraces(traceRetentionDays(), traceCleanupBatchSize())
      } catch {
        stats.candidate_traces!.retention_failures = 1
        process.stderr.write("[discovery-tracing] Retention cleanup failed; discovery continued.\n")
      }
    }
  }
  const atsJobs = persistableJobs.filter((job) => job.raw.sourceType === "ats")
  stats.ats_jobs_relevant = atsJobs.length
  stats.ats_jobs_retained = atsJobs.length
  stats.ats_jobs_actionable = atsJobs.filter((job) => evaluateFinalJobEligibility(job, profile).actionable).length
  stats.ats_jobs_preference_mismatch = atsJobs.filter((job) => {
    const eligibility = evaluateFinalJobEligibility(job, profile)
    return [eligibility.location, eligibility.language, eligibility.employmentType, eligibility.seniority].includes("ineligible")
  }).length
  stats.ats_jobs_unclear = atsJobs.filter((job) => {
    const eligibility = evaluateFinalJobEligibility(job, profile)
    return [eligibility.location, eligibility.language, eligibility.employmentType, eligibility.seniority].includes("unclear") || eligibility.role === "unclear"
  }).length
  if (!store || options.dryRun) {
    await flushCandidateTraces(false)
    stats.active_actionable = evidence.stats.finalActionable
    stats.final_actionable = evidence.stats.finalActionable
    stats.fit_ready = evidence.stats.fitReady
  }
  const sourceDetails = allSourceResults.map(({ detail, jobs: sourceJobs }) => {
    const { normalizedJobs: _normalizedCount, finalActionableJobs: _legacyEligible, ...genericDetail } = detail
    const sourceDiscoveredJobs = sourceJobs.flatMap((job) => normalizeDiscoveredJob(job, detail.name) ?? [])
    const roleStates = sourceDiscoveredJobs.map((job) => roleClassifications.get(discoveryKey(job)))
    const resolvedByKey = new Map(jobs.map((job) => [discoveryKey(job), job]))
    const finalActionable = sourceDiscoveredJobs.filter((job) => {
      const resolved = resolvedByKey.get(discoveryKey(job))
      return resolved?.validation?.status === "active" && evaluateFinalJobEligibility(resolved, profile).actionable
    }).length
    return { ...genericDetail, target_matches: roleStates.filter((role) => role === "target_match").length, target_adjacent: roleStates.filter((role) => role === "target_adjacent").length, final_actionable: finalActionable }
  })
  if (store && !options.dryRun) {
    let atsPersistenceComplete = true
    const runStoreOperation = async <T>(stage: string, operation: () => Promise<T>): Promise<T> => {
      try {
        return await operation()
      } catch (error) {
        const message = discoveryFailureMessage(stage, error)
        if (stage !== "finish search run") await markSearchRunFailed(store, { runId, stats, errorMessage: message })
        if (tracingEnabled && stage !== "finish search run" && !stage.startsWith("upserting job from ")) {
          const associationFailure = stage.startsWith("associating discovered")
          const suppressionFailureKey = stage.startsWith("checking application suppression for ")
            ? stage.slice("checking application suppression for ".length)
            : null
          for (const [key, trace] of traceByDiscoveryKey) {
            const alreadyPersisted = ["created", "updated", "suppressed"].includes(trace.final_outcome)
            const affected = suppressionFailureKey
              ? key === suppressionFailureKey && ["created", "updated"].includes(trace.final_outcome)
              : associationFailure
                ? alreadyPersisted
                : ["processing", "awaiting_identity_resolution"].includes(trace.final_outcome)
            if (!affected) continue
            const reasonCode = suppressionFailureKey ? "SUPPRESSION_CHECK_FAILED"
              : associationFailure ? "RUN_ASSOCIATION_FAILED" : "PERSISTENCE_FAILED"
            traceByDiscoveryKey.set(key, {
              ...appendTraceEvent(trace, {
                stage: "persistence",
                decision: "failed",
                reasonCode,
                evidenceStatus: "partial",
              }),
              final_outcome: suppressionFailureKey ? "suppression_check_failed"
                : associationFailure ? "run_association_failed" : "persistence_failed",
            })
          }
          await flushCandidateTraces(true)
          try {
            await store.finishSearchRun({
              runId,
              status: "failed",
              finishedAt: new Date().toISOString(),
              stats,
              errorMessage: message,
            })
          } catch {
            // Preserve the original persistence failure; diagnostics are best effort.
          }
        }
        throw new Error(message)
      }
    }
    const closedHistory = (atsResult?.results ?? []).flatMap((result) => result.closedJobs ?? [])
    const atsLifecycleStartedAt = performance.now()
    if (closedHistory.length && store.closeAtsJobs) {
      const closeResult = await runStoreOperation("persisting ATS lifecycle updates", () => store.closeAtsJobs!(closedHistory))
      stats.ats_job_rows_closed = closeResult.closed
      if (closeResult.errors.length) atsPersistenceComplete = false
      stats.errors.push(...closeResult.errors.map((message) => ({ source: "ats-lifecycle", message })))
    }
    recordTiming("ats_lifecycle_persistence_ms", atsLifecycleStartedAt)
    const processedJobIds: Array<number | string> = []
    const runAssociations = new Map<string, { jobId: number | string; outcome: AssociationOutcome; contexts: Record<string, unknown>[] }>()
    const loadJobsStartedAt = performance.now()
    const existingRows = [...await runStoreOperation("loading existing jobs", () => store.loadJobs())]
    recordTiming("load_existing_jobs_ms", loadJobsStartedAt)
    const existingByKey = new Map<string, Record<string, unknown>>()
    const existingByWeakIdentity = new Map<string, Record<string, unknown>[]>()
    for (const row of existingRows) {
      // Database rows: these columns are nullable text.
      const existing = normalizeDiscoveredJob({
        source: row.source,
        sourceJobId: row.source_job_id,
        sourceUrl: row.source_url,
        applicationUrl: row.application_url,
        company: row.company,
        title: row.title,
        location: row.location,
        remoteScope: row.remote_scope,
        employmentType: row.employment_type,
        description: row.description,
        descriptionKind: row.description_kind,
        postedAt: row.posted_at,
      } as NormalizedJob, String(row.source))
      if (existing) existingByKey.set(discoveryKey(existing), row)
      const weakKey = weakDuplicateBucketKey(row.company, row.title, row.location)
      const bucket = existingByWeakIdentity.get(weakKey) ?? []
      bucket.push(row)
      existingByWeakIdentity.set(weakKey, bucket)
    }
    const persistJobsStartedAt = performance.now()
    const persistedCandidates: Array<{
      job: DiscoveredJob
      existing: Record<string, unknown> | undefined
      observation: ReturnType<typeof sourceObservationFor>
      sourceContext: Record<string, unknown>
      persisted: { id: number | string; created: boolean; availabilityStatus?: string }
    }> = []
    for (const job of persistableJobs) {
      const existing = existingByKey.get(discoveryKey(job))
      const identityRaw: NormalizedJob = {
        ...job.raw, source: job.source, portal: job.source, sourceJobId: job.sourceJobId ?? undefined,
        sourceUrl: job.sourceUrl ?? undefined, applicationUrl: job.applicationUrl ?? undefined,
        title: job.title, company: job.company, location: job.location ?? undefined,
        remoteScope: job.remoteScope ?? undefined, employmentType: job.employmentType ?? undefined,
        description: job.description ?? undefined, validation: job.validation,
      }
      const observation = sourceObservationFor(identityRaw, job.source)
      const sourceContext = {
        mode: options.mode,
        discovery_method: job.raw.sourceType === "ats" ? "ats" : "portal",
        ats_provider: job.raw.sourceType === "ats" ? (job.raw.ats as Record<string, unknown> | undefined)?.provider : undefined,
        ats_board_identifier: job.raw.sourceType === "ats" ? (job.raw.ats as Record<string, unknown> | undefined)?.companyIdentifier : undefined,
        ats_requisition_id: job.raw.sourceType === "ats" ? (job.raw.ats as Record<string, unknown> | undefined)?.requisitionId : undefined,
        ats_registry_source: job.raw.sourceType === "ats" && job.raw.metadata && typeof job.raw.metadata === "object"
          ? (job.raw.metadata as Record<string, unknown>).registrySource
          : undefined,
        physical_identity_mode: stats.physical_identity_mode,
        query_terms: queries,
        query_matches: queryGroupsForMatches(acquisitionQueries(job), targetedQueries),
        possible_duplicate_job_ids: weakDuplicateCandidates(
          job,
          observation,
          existingByWeakIdentity.get(weakDuplicateBucketKey(job.company, job.title, job.location)) ?? [],
        ),
      }
      const traceKey = discoveryKey(job)
      if (tracingEnabled) {
        const trace = traceByDiscoveryKey.get(traceKey)
        if (trace) traceByDiscoveryKey.set(traceKey, appendTraceEvent(trace, {
          stage: "identity",
          decision: existing ? "unknown" : "not_attempted",
          reasonCode: existing ? "EXISTING_PHYSICAL_JOB_CANDIDATE" : "IDENTITY_RESOLUTION_ATTEMPTED",
          evidenceStatus: existing ? "present" : "partial",
        }))
      }
      let persisted: Awaited<ReturnType<typeof store.upsertJob>>
      try {
        persisted = await runStoreOperation(`upserting job from ${job.source}`, () => store.upsertJob({ job, existing, now: new Date().toISOString(), context: sourceContext }))
      } catch (error) {
        if (tracingEnabled) {
          const trace = traceByDiscoveryKey.get(traceKey)
          if (trace) traceByDiscoveryKey.set(traceKey, {
            ...appendTraceEvent(trace, { stage: "persistence", decision: "failed", reasonCode: "PERSISTENCE_FAILED", evidenceStatus: "present" }),
            final_outcome: "persistence_failed",
          })
          await flushCandidateTraces(true)
          try {
            await store.finishSearchRun({
              runId,
              status: "failed",
              finishedAt: new Date().toISOString(),
              stats,
              errorMessage: error instanceof Error ? error.message : "Discovery persistence failed",
            })
          } catch {
            // Keep the original business-persistence failure authoritative.
          }
        }
        throw error
      }
      if (persisted.physicalIdentityMode) {
        stats.physical_identity_mode = persisted.physicalIdentityMode
        sourceContext.physical_identity_mode = persisted.physicalIdentityMode
      }
      if (persisted.identityConflict || persisted.id === null) {
        if (job.raw.sourceType === "ats") atsPersistenceComplete = false
        stats.errors.push({ source: job.source, message: "Physical identity conflict or source URL collision; listing skipped for reconciliation." })
        if (tracingEnabled) {
          const trace = traceByDiscoveryKey.get(traceKey)
          if (trace) traceByDiscoveryKey.set(traceKey, {
            ...appendTraceEvent(trace, { stage: "identity", decision: "skipped", reasonCode: "IDENTITY_CONFLICT", evidenceStatus: "conflicting" }),
            final_outcome: "identity_conflict",
          })
        }
        continue
      }
      if (tracingEnabled) {
        const trace = traceByDiscoveryKey.get(traceKey)
        if (trace) traceByDiscoveryKey.set(traceKey, {
          ...appendTraceEvent(trace, {
            stage: "identity",
            decision: "passed",
            reasonCode: persisted.created ? "NEW_PHYSICAL_JOB" : "EXISTING_PHYSICAL_JOB",
            evidenceStatus: "present",
          }),
          physical_job_id: persisted.id,
          final_outcome: persisted.created ? "created" : "updated",
        })
      }
      const persistedRow = {
        id: persisted.id,
        source: job.source,
        source_job_id: job.sourceJobId,
        source_url: job.sourceUrl,
        application_url: job.applicationUrl,
        company: job.company,
        title: job.title,
        location: job.location,
      }
      const weakKey = weakDuplicateBucketKey(persistedRow.company, persistedRow.title, persistedRow.location)
      const bucket = existingByWeakIdentity.get(weakKey) ?? []
      bucket.push(persistedRow)
      existingByWeakIdentity.set(weakKey, bucket)
      processedJobIds.push(persisted.id)
      if (persisted.created) stats.new_jobs += 1
      else stats.existing_jobs += 1
      persistedCandidates.push({ job, existing, observation, sourceContext, persisted: { ...persisted, id: persisted.id } })
    }
    recordTiming("job_upserts_and_identity_context_ms", persistJobsStartedAt)
    const suppressionStartedAt = performance.now()
    const suppressionResults = await mapWithConcurrency(persistedCandidates, 8, (candidate) =>
      runStoreOperation(`checking application suppression for ${discoveryKey(candidate.job)}`, () => store.isSuppressed({
        userId: profile.user_id,
        job: candidate.job,
        jobId: candidate.persisted.id,
      })),
    )
    recordTiming("suppression_checks_ms", suppressionStartedAt)
    const associationContextStartedAt = performance.now()
    for (const [index, candidate] of persistedCandidates.entries()) {
      const { job, existing, observation, sourceContext, persisted } = candidate
      const suppressed = suppressionResults[index]
      if (suppressed) {
        stats.suppressed += 1
        if (tracingEnabled) {
          const trace = traceByDiscoveryKey.get(discoveryKey(job))
          if (trace) traceByDiscoveryKey.set(discoveryKey(job), {
            ...appendTraceEvent(trace, { stage: "persistence", decision: "suppressed", reasonCode: "SUPPRESSED", evidenceStatus: "present" }),
            physical_job_id: persisted.id,
            final_outcome: "suppressed",
          })
        }
        runAssociations.set(String(persisted.id), {
          jobId: persisted.id,
          outcome: "suppressed",
          contexts: [...(runAssociations.get(String(persisted.id))?.contexts ?? []), {
            ...sourceContext, source: job.source, source_job_id: job.sourceJobId,
            identity_observation: storageObservation(observation, sourceContext),
            eligibility_outcome: "suppressed_history",
          }],
        })
        continue
      }
      const eligibility = evaluateFinalJobEligibility(job, profile)
      if (tracingEnabled) {
        const trace = traceByDiscoveryKey.get(discoveryKey(job))
        if (trace) traceByDiscoveryKey.set(discoveryKey(job), appendTraceEvent(trace, {
          stage: "final_eligibility",
          decision: eligibility.actionable ? "passed" : "unknown",
          reasonCode: eligibility.actionable ? "ELIGIBLE_FOR_REVIEW" : "RETAINED_FOR_REVIEW",
          evidenceStatus: eligibility.metadata_unresolved ? "partial" : "present",
        }))
      }
      const preferenceStates = {
        location: eligibility.location,
        language: eligibility.language,
        employment_type: eligibility.employmentType,
        seniority: eligibility.seniority,
      }
      const mismatches = Object.entries(preferenceStates).filter(([, state]) => state === "ineligible").map(([field]) => field)
      const unclear = Object.entries(preferenceStates).filter(([, state]) => state === "unclear").map(([field]) => field)
      if (eligibility.role !== "target_match") unclear.push("role")
      if (eligibility.metadata_unresolved) unclear.push("metadata")
      const eligibilityOutcome = mismatches.length ? "preference_mismatch"
        : unclear.length ? "eligibility_unclear"
        : eligibility.actionable ? "actionable" : "verification_pending"
      if (eligibility.actionable) {
        stats.active_actionable += 1
        stats.final_actionable += 1
        if (job.descriptionKind === "full") stats.fit_ready += 1
      }
      if (mismatches.length) stats.preference_mismatches_retained += 1
      else if (unclear.length) stats.eligibility_unclear_retained += 1
      const canonicalLifecycle = persisted.availabilityStatus
        ?? (job.validation?.status === "uncertain" ? "unknown" : job.validation?.status)
        ?? text(existing?.availability_status)
      const lifecycleOutcome: AssociationOutcome = canonicalLifecycle === "expired" ? "expired"
        : canonicalLifecycle === "validation_failed" ? "validation_failed"
        : canonicalLifecycle === "active" ? (persisted.created ? "new" : "rediscovered")
        : "unknown"
      const outcome = lifecycleOutcome !== "rediscovered"
          ? lifecycleOutcome
          : persisted.created ? "new" : "rediscovered"
      const context = {
          mode: options.mode,
          discovery_method: job.raw.sourceType === "ats" ? "ats" : "portal",
          ats_provider: job.raw.sourceType === "ats" ? (job.raw.ats as Record<string, unknown> | undefined)?.provider : undefined,
          ats_board_identifier: job.raw.sourceType === "ats" ? (job.raw.ats as Record<string, unknown> | undefined)?.companyIdentifier : undefined,
          ats_requisition_id: job.raw.sourceType === "ats" ? (job.raw.ats as Record<string, unknown> | undefined)?.requisitionId : undefined,
          ats_registry_source: job.raw.sourceType === "ats" && job.raw.metadata && typeof job.raw.metadata === "object"
            ? (job.raw.metadata as Record<string, unknown>).registrySource
            : undefined,
          physical_identity_mode: stats.physical_identity_mode,
          query_terms: queries,
          query_matches: queryGroupsForMatches(acquisitionQueries(job), targetedQueries),
          source: job.source,
          source_job_id: job.sourceJobId,
          eligibility_outcome: eligibilityOutcome,
          preference_mismatch_fields: mismatches,
          eligibility_unclear_fields: unclear,
          work_model_verdict: classifyWorkModel({
            title: job.title,
            location: job.location,
            remoteScope: job.remoteScope,
            description: job.description,
            structuredWorkModel: job.raw.sourceType === "ats" ? text(job.raw.workplaceType) : null,
          }),
          role_eligibility: eligibility.role,
          location_eligibility: eligibility.location,
          language_eligibility: eligibility.language,
          employment_type_eligibility: eligibility.employmentType,
          seniority_eligibility: eligibility.seniority,
          metadata_unresolved: eligibility.metadata_unresolved,
          metadata_issues: eligibility.metadata_issues,
          identity_observation: storageObservation(observation, sourceContext),
        }
      const previousAssociation = runAssociations.get(String(persisted.id))
      if (tracingEnabled) {
        const trace = traceByDiscoveryKey.get(discoveryKey(job))
        if (trace) traceByDiscoveryKey.set(discoveryKey(job), {
          ...appendTraceEvent(trace, {
            stage: "persistence",
            decision: "persisted",
            reasonCode: persisted.created ? "CREATED" : "UPDATED",
            evidenceStatus: "present",
          }),
          physical_job_id: persisted.id,
          final_outcome: persisted.created ? "created" : "updated",
        })
      }
      runAssociations.set(String(persisted.id), {
        jobId: persisted.id,
        outcome: previousAssociation?.outcome === "suppressed" ? "suppressed" : outcome,
        contexts: [...(previousAssociation?.contexts ?? []), context],
      })
    }
    recordTiming("association_context_classification_ms", associationContextStartedAt)
    const associationStartedAt = performance.now()
    const associationInputs = [...runAssociations.values()].map((association) => {
      const allContexts = association.contexts
      return {
        runId,
        jobId: association.jobId,
        outcome: association.outcome,
        context: {
          ...consolidateRunJobObservationContexts(allContexts),
        },
      }
    })
    if (store.associateRunJobs) {
      await runStoreOperation("associating discovered jobs with search run", () => store.associateRunJobs!(associationInputs))
    } else {
      for (const association of associationInputs) {
        await runStoreOperation("associating discovered job with search run", () => store.associateRunJob(association))
      }
    }
    recordTiming("run_associations_ms", associationStartedAt)
    await flushCandidateTraces(true)
    const failedSources = allSourceResults.filter((result) => !result.detail.success).length
    const status = failedSources === 0 && stats.errors.length === 0 ? "completed" : jobs.length || stats.errors.length ? "partial" : "failed"
    timings.pipeline_pre_finalize_ms = Math.max(0, Math.round(performance.now() - pipelineStartedAt))
    const finalizeStartedAt = performance.now()
    await runStoreOperation("finish search run", () => store.finishSearchRun({ runId, status, finishedAt: new Date().toISOString(), stats, errorMessage: errors.length ? errors.map((item) => `${item.source}: ${item.message}`).join("; ") : undefined }))
    recordTiming("finish_search_run_ms", finalizeStartedAt)
    if (status !== "failed" && atsPersistenceComplete && atsResult?.history) {
      try {
        await atsResult.history.commitSuccessfulFetches(atsResult.results)
      } catch {
        // Keep retryable history if committing the successful freshness write fails.
      }
    }
    timings.pipeline_total_ms = Math.max(0, Math.round(performance.now() - pipelineStartedAt))
    const uniqueProcessedIds = [...new Map(processedJobIds.map((id) => [String(id), id])).values()]
    return { runId, profile, mode: options.mode, queries, stats, jobs: persistableJobs, sourceDetails, sourceSelection, processedJobIds: uniqueProcessedIds, processedAt: startedAt }
  }
  timings.pipeline_total_ms = Math.max(0, Math.round(performance.now() - pipelineStartedAt))
  return { runId, profile, mode: options.mode, queries, stats, jobs: persistableJobs, sourceDetails, sourceSelection, processedJobIds: [], processedAt: startedAt }
}

async function main(): Promise<void> {
  const [, , modeArg, ...flags] = process.argv
  if (modeArg !== "targeted" && modeArg !== "broad") throw new Error("usage: bun run tools/generic_discovery.ts <targeted|broad> [--dry-run] [--limit N]")
  const dryRun = flags.includes("--dry-run")
  const limitIndex = flags.indexOf("--limit")
  const limit = limitIndex >= 0 ? Number(flags[limitIndex + 1]) : undefined
  const userIdIndex = flags.indexOf("--user-id")
  const userId = userIdIndex >= 0 ? flags[userIdIndex + 1]?.trim() : process.env.PAIRROLE_USER_ID?.trim()
  if (!userId) throw new Error("--user-id or PAIRROLE_USER_ID is required")
  const store = await createSupabaseDiscoveryStoreFromEnv()
  const result = await runGenericDiscovery({ mode: modeArg, store, dryRun, limit, userId })
  process.stdout.write(`${JSON.stringify({ runId: result.runId, profile: result.profile.name, mode: result.mode, stage: "discovery_and_eligibility", processedAt: result.processedAt, queries: result.queries, stats: result.stats, processedJobIds: result.processedJobIds, sources: result.sourceDetails }, null, 2)}\n`)
}

if (import.meta.main) main().catch((error) => { process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`); process.exit(1) })
