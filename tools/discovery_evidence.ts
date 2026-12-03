/** Verifying and hydrating discovered jobs: availability checks, description enrichment and evidence. */
import { validateJobs, type NormalizedJob, type ValidationStats } from "./job_availability_validator"
import { emptyEnrichmentStats, enrichJobs, needsEnrichment, type EnrichmentStats } from "./job_detail_enrichment"
import { classifyWorkModel } from "./work_model"
import { sanitizeTraceReason, sanitizeTraceUrl, type CandidateTraceEvent } from "./discovery_candidate_tracing"
import { type DiscoveredJob, type SearchProfileRecord } from "./discovery_types"
import { discoveryKey, normalizeDiscoveredJob, text } from "./discovery_normalize"
import { configuredJdEnrichmentBudget } from "./discovery_config"
import { type FinalJobEligibility, type RoleEligibility, classifyLocationEligibility, classifyTargetRole, evaluateFinalJobEligibility } from "./discovery_eligibility"

export interface EvidenceGatheringResult {
  jobs: DiscoveredJob[]
  initialRoleClassifications: Map<string, RoleEligibility>
  roleClassifications: Map<string, RoleEligibility>
  candidateEvents: Map<string, CandidateTraceEvent[]>
  candidateFacts: Map<string, Record<string, unknown>>
  stats: {
    earlyUnrelatedExclusions: number
    earlyPreferenceExclusions: number
    targetMatches: number
    targetAdjacent: number
    unrelated: number
    excluded: number
    locationIneligible: number
    locationUnclear: number
    languageIneligible: number
    languageUnclear: number
    employmentTypeIneligible: number
    employmentTypeUnclear: number
    seniorityIneligible: number
    metadataUnresolved: number
    targetAdjacentSentForEvidence: number
    locationUnclearSentForEvidence: number
    livenessFailures: number
    jdHydrationSuccesses: number
    jdHydrationFailures: number
    jdHydration: EnrichmentStats
    roleResolvedAfterJd: number
    locationResolvedAfterJd: number
    finalActionable: number
    fitReady: number
    validationCacheHits: number
    validationNetworkChecks: number
    validationMs: number
    hydrationMs: number
    screeningMs: number
    classificationMs: number
  }
}

export function evidenceValidationOptions(now: Date, forceRevalidate = false): { includeUnvalidated: true; now: Date; useCache: boolean } {
  return { includeUnvalidated: true, now, useCache: !forceRevalidate }
}

/** Verify profile-targeted/adjacent jobs, hydrate only live missing JDs, then re-evaluate preferences. */
export async function verifyAndHydrateDiscoveredJobs(
  inputJobs: DiscoveredJob[],
  profile: SearchProfileRecord,
  options: {
    now?: Date
    forceRevalidate?: boolean
    traceCandidates?: boolean
    traceCandidateKeys?: ReadonlySet<string>
    validator?: (jobs: NormalizedJob[]) => Promise<{ all: NormalizedJob[]; results: NormalizedJob[]; stats?: Pick<ValidationStats, "cacheHits" | "networkValidations"> }>
    enricher?: (jobs: NormalizedJob[]) => Promise<{ jobs: NormalizedJob[]; stats: EnrichmentStats }>
  } = {},
): Promise<EvidenceGatheringResult> {
  const now = options.now ?? new Date()
  const tracingEnabled = options.traceCandidates === true
  const candidateEvents = new Map<string, CandidateTraceEvent[]>()
  const candidateFacts = new Map<string, Record<string, unknown>>()
  const initialEligibilityByKey = new Map<string, FinalJobEligibility>()
  const shouldTrace = (job: DiscoveredJob) => tracingEnabled
    && (!options.traceCandidateKeys || options.traceCandidateKeys.has(discoveryKey(job)))
  const addEvent = (job: DiscoveredJob, event: CandidateTraceEvent) => {
    if (!shouldTrace(job)) return
    const key = discoveryKey(job)
    candidateEvents.set(key, [...(candidateEvents.get(key) ?? []), event])
  }
  const screeningStartedAt = performance.now()
  const initialRoleClassifications = new Map(inputJobs.map((job) => [discoveryKey(job), classifyTargetRole(job.title, profile)]))
  const initialLocationByKey = new Map(inputJobs.map((job) => [discoveryKey(job), classifyLocationEligibility(job, profile)]))
  if (tracingEnabled) for (const job of inputJobs) {
    if (!shouldTrace(job)) continue
    const role = initialRoleClassifications.get(discoveryKey(job)) ?? "unclear"
    const roleCode = role === "target_match" ? "ROLE_RELEVANT"
      : role === "target_adjacent" ? "ROLE_ADJACENT"
        : role === "unrelated" ? "ROLE_UNRELATED"
          : role === "excluded" ? "ROLE_EXCLUDED" : "ROLE_UNCERTAIN"
    addEvent(job, {
      stage: "role_screen",
      decision: role === "unrelated" || role === "excluded" ? "rejected" : role === "unclear" ? "unknown" : "passed",
      reasonCode: roleCode,
      evidenceStatus: job.title ? "present" : "missing",
    })
    const initialEligibility = evaluateFinalJobEligibility(job, profile)
    initialEligibilityByKey.set(discoveryKey(job), initialEligibility)
    for (const [dimension, state] of [
      ["location", initialEligibility.location],
      ["language", initialEligibility.language],
      ["employment_type", initialEligibility.employmentType],
      ["seniority", initialEligibility.seniority],
    ] as const) {
      const reasonCode = state === "eligible" ? `${dimension.toUpperCase()}_ELIGIBLE`
        : state === "ineligible" ? `${dimension.toUpperCase()}_INCOMPATIBLE`
          : `${dimension.toUpperCase()}_UNRESOLVED`
      addEvent(job, {
        stage: "preference_screen",
        decision: state === "eligible" ? "passed" : state === "ineligible" ? "rejected" : "unknown",
        reasonCode,
        evidenceStatus: state === "unclear" ? "missing" : "present",
      })
    }
  }
  const earlyUnrelatedExclusions = inputJobs.filter((job) => initialRoleClassifications.get(discoveryKey(job)) === "unrelated").length
  const earlyPreferenceExclusions = inputJobs.filter((job) => initialRoleClassifications.get(discoveryKey(job)) === "excluded").length
  const evidenceCandidates = inputJobs.filter((job) => {
    const role = initialRoleClassifications.get(discoveryKey(job))
    if (role !== "target_match" && role !== "target_adjacent") return false
    const final = initialEligibilityByKey.get(discoveryKey(job)) ?? evaluateFinalJobEligibility(job, profile)
    if (final.location === "ineligible" || final.language === "ineligible" || final.employmentType === "ineligible" || final.seniority === "ineligible") return false
    return true
  })
  const evidenceCandidateKeys = tracingEnabled
    ? new Set(evidenceCandidates.filter(shouldTrace).map(discoveryKey))
    : new Set<string>()
  if (tracingEnabled) for (const job of inputJobs) {
    if (!shouldTrace(job)) continue
    if (!evidenceCandidateKeys.has(discoveryKey(job))) {
      addEvent(job, { stage: "verification", decision: "not_attempted", reasonCode: "VALIDATION_NOT_ATTEMPTED", evidenceStatus: "not_checked" })
      addEvent(job, { stage: "jd_hydration", decision: "not_attempted", reasonCode: "JD_HYDRATION_NOT_ATTEMPTED", evidenceStatus: "not_checked" })
    }
  }
  const screeningMs = Math.max(0, Math.round(performance.now() - screeningStartedAt))
  const validator = options.validator ?? (async (jobs: NormalizedJob[]) => {
    const result = await validateJobs(jobs, evidenceValidationOptions(now, options.forceRevalidate))
    return { all: result.all, results: result.results, stats: result.stats }
  })
  const boardVerified = evidenceCandidates.filter((job) => job.raw.sourceType === "ats" && job.validation?.status === "active" && job.validation.method === "ats_api")
  const needsListingVerification = evidenceCandidates.filter((job) => !boardVerified.includes(job))
  const validationStartedAt = performance.now()
  const validated = await validator(needsListingVerification.map((job) => ({ ...job.raw, validation: undefined })))
  const validationMs = Math.max(0, Math.round(performance.now() - validationStartedAt))
  const byKey = new Map(validated.all.flatMap((raw) => {
    const normalizedJob = normalizeDiscoveredJob(raw, String(raw.source ?? "unknown"))
    return normalizedJob ? [[discoveryKey(normalizedJob), raw.validation] as const] : []
  }))
  const liveJobs = inputJobs.map((job) => ({
    ...job,
    validation: job.raw.sourceType === "ats" && job.validation?.status === "active" && job.validation.method === "ats_api"
      ? job.validation
      : byKey.get(discoveryKey(job)),
  }))
  const liveJobsByKey = new Map(tracingEnabled
    ? liveJobs.filter(shouldTrace).map((job) => [discoveryKey(job), job] as const)
    : [])
  if (tracingEnabled) for (const job of evidenceCandidates) {
    if (!shouldTrace(job)) continue
    const checked = liveJobsByKey.get(discoveryKey(job))
    const validation = checked?.validation
    const status = validation?.status
    const reasonCode = status === "active" ? "LISTING_ACTIVE"
      : status === "expired" ? "LISTING_EXPIRED"
        : status === "validation_failed" ? "LISTING_VALIDATION_FAILED"
          : status === "uncertain" ? "LISTING_UNCERTAIN" : "LISTING_UNVERIFIED"
    addEvent(job, {
      stage: "verification",
      decision: status === "active" ? "passed" : status === "expired" ? "rejected" : status === "validation_failed" ? "failed" : "unknown",
      reasonCode,
      evidenceStatus: status ? "present" : "missing",
    })
    if (validation) candidateFacts.set(discoveryKey(job), {
      ...(candidateFacts.get(discoveryKey(job)) ?? {}),
      verification: {
        status: validation.status,
        method: validation.method,
        confidence: validation.confidence,
        ...(Number.isSafeInteger(validation.httpStatus) ? { http_status: validation.httpStatus } : {}),
        ...(sanitizeTraceReason(validation.reason) ? { reason: sanitizeTraceReason(validation.reason) } : {}),
        ...(sanitizeTraceUrl(validation.finalUrl) ? { final_url: sanitizeTraceUrl(validation.finalUrl) } : {}),
        checked_at: validation.checkedAt,
      },
    })
  }
  const liveForHydration = liveJobs.filter((job) =>
    job.validation?.status === "active"
    && (job.descriptionKind !== "full" || (options.forceRevalidate === true && needsEnrichment(job.raw)))
  )
  const enrichmentBudget = configuredJdEnrichmentBudget()
  const hydrationStartedAt = performance.now()
  const enrichmentResult = liveForHydration.length
    ? await (options.enricher ?? ((items) => enrichJobs(items, { now, maxJobs: enrichmentBudget })))(liveForHydration.map((job) => ({
      ...job.raw,
      description: job.description ?? undefined,
      location: job.location ?? undefined,
      remoteScope: job.remoteScope ?? undefined,
    })))
    : { jobs: [], stats: emptyEnrichmentStats(enrichmentBudget) }
  const hydrationMs = Math.max(0, Math.round(performance.now() - hydrationStartedAt))
  const enrichedByKey = new Map(enrichmentResult.jobs.flatMap((raw) => {
    const enriched = normalizeDiscoveredJob(raw, String(raw.source ?? "unknown"))
    return enriched ? [[discoveryKey(enriched), enriched] as const] : []
  }))
  const jobs = liveJobs.map((job) => {
    const enriched = enrichedByKey.get(discoveryKey(job))
    return enriched ? { ...enriched, validation: job.validation } : job
  })
  if (tracingEnabled) for (const job of liveForHydration) {
    if (!shouldTrace(job)) continue
    const hydrated = enrichedByKey.get(discoveryKey(job))
    const full = hydrated?.descriptionKind === "full"
    const detail = hydrated?.raw.metadata && typeof hydrated.raw.metadata === "object"
      ? (hydrated.raw.metadata as Record<string, unknown>).detailEnrichment as Record<string, unknown> | undefined
      : undefined
    const detailStatus = typeof detail?.status === "string" ? detail.status : "unknown"
    addEvent(job, {
      stage: "jd_hydration",
      decision: full ? "passed" : detailStatus === "deferred" || detailStatus === "not_supported" ? "not_attempted" : "unknown",
      reasonCode: full ? "JD_AVAILABLE" : `JD_HYDRATION_${detailStatus.toUpperCase()}`,
      evidenceStatus: full ? "present" : "partial",
    })
    candidateFacts.set(discoveryKey(job), {
      ...(candidateFacts.get(discoveryKey(job)) ?? {}),
      jd_hydration: {
        status: detailStatus,
        attempted: Boolean(detail && !detail.cacheHit && !["deferred", "not_supported", "not_needed"].includes(detailStatus)),
        selected_by_budget: Boolean(detail && !detail.cacheHit && !["deferred", "not_supported", "not_needed"].includes(detailStatus)),
        result: full ? "full_description" : "description_incomplete",
      },
    })
  }
  const hydrationKeys = new Set(tracingEnabled ? liveForHydration.filter(shouldTrace).map(discoveryKey) : [])
  if (tracingEnabled) for (const job of liveJobs) {
    if (!shouldTrace(job)) continue
    if (!hydrationKeys.has(discoveryKey(job)) && job.validation?.status === "active") {
      addEvent(job, {
        stage: "jd_hydration",
        decision: job.descriptionKind === "full" ? "passed" : "not_attempted",
        reasonCode: job.descriptionKind === "full" ? "JD_AVAILABLE" : "JD_HYDRATION_NOT_NEEDED_OR_NOT_SELECTED",
        evidenceStatus: job.descriptionKind === "full" ? "present" : job.descriptionKind === "snippet" ? "partial" : "missing",
      })
    }
  }
  if (tracingEnabled) for (const job of liveJobs) {
    if (!shouldTrace(job)) continue
    if (evidenceCandidateKeys.has(discoveryKey(job)) && job.validation?.status !== "active") {
      addEvent(job, { stage: "jd_hydration", decision: "not_attempted", reasonCode: "JD_HYDRATION_NOT_ATTEMPTED", evidenceStatus: "not_checked" })
    }
  }
  const classificationStartedAt = performance.now()
  const classifiedJobs = jobs.map((job) => ({ job, eligibility: evaluateFinalJobEligibility(job, profile) }))
  if (tracingEnabled) for (const { job, eligibility } of classifiedJobs) {
    if (!shouldTrace(job)) continue
    const role = eligibility.role
    addEvent(job, {
      stage: "final_eligibility",
      decision: role === "unrelated" || role === "excluded" ? "rejected" : role === "unclear" ? "unknown" : "passed",
      reasonCode: role === "target_match" ? "ROLE_RELEVANT_AFTER_EVIDENCE"
        : role === "target_adjacent" ? "ROLE_ADJACENT_AFTER_EVIDENCE"
          : role === "unrelated" ? "ROLE_UNRELATED_AFTER_EVIDENCE"
            : role === "excluded" ? "ROLE_EXCLUDED_AFTER_EVIDENCE" : "ROLE_UNCERTAIN_AFTER_EVIDENCE",
      evidenceStatus: job.descriptionKind === "full" ? "present" : job.descriptionKind === "snippet" ? "partial" : "missing",
    })
    candidateFacts.set(discoveryKey(job), {
      ...(candidateFacts.get(discoveryKey(job)) ?? {}),
      final_eligibility: {
        role: eligibility.role,
        location: eligibility.location,
        language: eligibility.language,
        employment_type: eligibility.employmentType,
        seniority: eligibility.seniority,
        metadata_unresolved: eligibility.metadata_unresolved,
        metadata_issue_codes: eligibility.metadata_issues,
        actionable: eligibility.actionable,
        description_kind: job.descriptionKind,
        work_model: classifyWorkModel({
          title: job.title,
          location: job.location,
          remoteScope: job.remoteScope,
          description: job.description,
          structuredWorkModel: job.raw.sourceType === "ats" ? text(job.raw.workplaceType) : null,
        }),
      },
    })
    for (const [dimension, state] of [
      ["location", eligibility.location],
      ["language", eligibility.language],
      ["employment_type", eligibility.employmentType],
      ["seniority", eligibility.seniority],
    ] as const) {
      addEvent(job, {
        stage: "final_eligibility",
        decision: state === "eligible" ? "passed" : state === "ineligible" ? "rejected" : "unknown",
        reasonCode: state === "eligible" ? `${dimension.toUpperCase()}_ELIGIBLE`
          : state === "ineligible" ? `${dimension.toUpperCase()}_INCOMPATIBLE`
            : `${dimension.toUpperCase()}_UNRESOLVED`,
        evidenceStatus: state === "unclear" ? "missing" : "present",
      })
    }
  }
  const finalEligibilityByKey = new Map(classifiedJobs.map(({ job, eligibility }) => [discoveryKey(job), eligibility]))
  const roleClassifications = new Map(classifiedJobs.map(({ job, eligibility }) => [discoveryKey(job), eligibility.role]))
  const jobsByKey = new Map(jobs.map((job) => [discoveryKey(job), job]))
  const livenessFailures = evidenceCandidates.filter((candidate) => jobsByKey.get(discoveryKey(candidate))?.validation?.status !== "active").length
  const jdHydrationSuccesses = liveForHydration.filter((job) => enrichedByKey.get(discoveryKey(job))?.descriptionKind === "full").length
  const roleResolvedAfterJd = inputJobs.filter((job) => initialRoleClassifications.get(discoveryKey(job)) === "target_adjacent" && roleClassifications.get(discoveryKey(job)) !== "target_adjacent" && roleClassifications.get(discoveryKey(job)) !== "unclear").length
  const locationResolvedAfterJd = inputJobs.filter((job) =>
    initialLocationByKey.get(discoveryKey(job)) === "unclear"
    && finalEligibilityByKey.get(discoveryKey(job))?.location !== "unclear"
  ).length
  const finalActionableJobs = classifiedJobs.filter(({ eligibility }) => eligibility.actionable).map(({ job }) => job)
  const classificationMs = Math.max(0, Math.round(performance.now() - classificationStartedAt))
  const eligibilityRows = classifiedJobs.map(({ eligibility }) => eligibility)
  const eligibilityStats = {
    locationIneligible: eligibilityRows.filter((item) => item.location === "ineligible").length,
    locationUnclear: eligibilityRows.filter((item) => item.location === "unclear").length,
    languageIneligible: eligibilityRows.filter((item) => item.language === "ineligible").length,
    languageUnclear: eligibilityRows.filter((item) => item.language === "unclear").length,
    employmentTypeIneligible: eligibilityRows.filter((item) => item.employmentType === "ineligible").length,
    employmentTypeUnclear: eligibilityRows.filter((item) => item.employmentType === "unclear").length,
    seniorityIneligible: eligibilityRows.filter((item) => item.seniority === "ineligible").length,
    metadataUnresolved: eligibilityRows.filter((item) => item.metadata_unresolved).length,
  }
  return {
    jobs,
    initialRoleClassifications,
    roleClassifications,
    candidateEvents,
    candidateFacts,
    stats: {
      earlyUnrelatedExclusions,
      earlyPreferenceExclusions,
      targetMatches: [...roleClassifications.values()].filter((value) => value === "target_match").length,
      targetAdjacent: [...roleClassifications.values()].filter((value) => value === "target_adjacent").length,
      unrelated: [...roleClassifications.values()].filter((value) => value === "unrelated").length,
      excluded: [...roleClassifications.values()].filter((value) => value === "excluded").length,
      ...eligibilityStats,
      targetAdjacentSentForEvidence: evidenceCandidates.filter((job) => initialRoleClassifications.get(discoveryKey(job)) === "target_adjacent").length,
      locationUnclearSentForEvidence: evidenceCandidates.filter((job) => classifyLocationEligibility(job, profile) === "unclear").length,
      livenessFailures,
      jdHydrationSuccesses,
      jdHydrationFailures: Math.max(0, liveForHydration.length - jdHydrationSuccesses),
      jdHydration: enrichmentResult.stats,
      roleResolvedAfterJd,
      locationResolvedAfterJd,
      finalActionable: finalActionableJobs.length,
      fitReady: finalActionableJobs.filter((job) => job.descriptionKind === "full").length,
      validationCacheHits: validated.stats?.cacheHits ?? 0,
      validationNetworkChecks: validated.stats?.networkValidations ?? 0,
      validationMs,
      hydrationMs,
      screeningMs,
      classificationMs,
    },
  }
}
