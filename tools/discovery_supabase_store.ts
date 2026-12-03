/** Supabase-backed DiscoveryStore: search runs, job upserts, suppression and candidate traces. */
import { recordPostgrestResponse } from "./postgrest_metrics"
import { normalizeCacheUrl, type NormalizedJob } from "./job_availability_validator"
import { sourceObservationFor, storageObservation } from "./job_identity"
import type { HistoricalJob } from "./job_history"
import { type CandidateTraceRecord } from "./discovery_candidate_tracing"
import { type AssociationOutcome, type CandidateTracePersistenceResult, type DiscoveredJob, type DiscoveryMode, type DiscoveryStats, type DiscoveryStore, type SearchProfileRecord, emptyCandidateTraceWriteStats } from "./discovery_types"
import { mergePersistedJobPayload } from "./discovery_normalize"

function jsonBody(value: unknown): BodyInit { return JSON.stringify(value) }

class SupabaseRequestError extends Error {
  constructor(
    readonly status: number,
    readonly code: string | undefined,
    readonly databaseMessage: string | undefined,
    readonly method: string,
    readonly table: string,
    readonly constraint: string | undefined,
  ) {
    const constraintLabel = constraint ? `, constraint ${constraint}` : ""
    super(`Supabase ${method} ${table} failed (HTTP ${status}${code ? `, SQLSTATE ${code}` : ""}${constraintLabel})`)
  }
}

function safeDatabaseConstraint(message: unknown): string | undefined {
  if (typeof message !== "string") return undefined
  return message.match(/\bconstraint\s+"([A-Za-z0-9_]+)"/i)?.[1]
}

export function discoveryFailureMessage(stage: string, error: unknown): string {
  if (error instanceof SupabaseRequestError) {
    return `Discovery persistence failed during ${stage}: ${error.message}`
  }
  const kind = error instanceof Error ? error.name : "Error"
  return `Discovery persistence failed during ${stage} (${kind})`
}

export async function markSearchRunFailed(store: DiscoveryStore, input: {
  runId: number | string
  stats: DiscoveryStats
  errorMessage: string
}): Promise<void> {
  try {
    await store.finishSearchRun({
      runId: input.runId,
      status: "failed",
      finishedAt: new Date().toISOString(),
      stats: input.stats,
      errorMessage: input.errorMessage,
    })
  } catch {
    // Preserve the original persistence failure; a failed status update is best effort.
  }
}

function isMissingPhase1ESchema(error: unknown): boolean {
  return error instanceof SupabaseRequestError
    && (
      error.code === "PGRST202"
      || (error.code === "42P01" && /job_source_observations|job_identity_keys/i.test(error.databaseMessage ?? ""))
    )
}

function isJobSourceUrlCollision(error: unknown): boolean {
  return error instanceof SupabaseRequestError
    && error.code === "23505"
    && error.constraint === "jobs_source_source_url_key"
}

type SuppressionRetryDependencies = {
  now: () => number
  sleep: (durationMs: number) => Promise<void>
  random: () => number
  timeoutSignal: (durationMs: number) => AbortSignal
}

function isRetryableSuppressionError(error: unknown): boolean {
  // A 500 may be a deterministic SQL/function exception; only gateway/service 5xx are retried.
  if (error instanceof SupabaseRequestError) return [502, 503, 504].includes(error.status)
  if (!(error instanceof Error)) return false
  return error instanceof TypeError || error.name === "AbortError" || error.name === "TimeoutError"
}

function safeSuppressionErrorDetails(error: unknown): { status: number | null; code: string | null } {
  if (error instanceof SupabaseRequestError) {
    return {
      status: error.status,
      code: error.code && /^[A-Za-z0-9_-]{1,32}$/.test(error.code) ? error.code : null,
    }
  }
  const cause = error instanceof Error && error.cause && typeof error.cause === "object"
    ? error.cause as { code?: unknown }
    : null
  const code = cause?.code
  return {
    status: null,
    code: typeof code === "string" && /^[A-Za-z0-9_-]{1,32}$/.test(code) ? code : null,
  }
}

function logSuppressionDiagnostic(input: {
  outcome: "retrying" | "transient_error_recovered" | "retries_exhausted" | "permanent_nonretryable_error"
  attempt: number
  maxAttempts: number
  error: unknown
  retryable: boolean
  retryDelayMs: number
  startedAt: number
  now: () => number
}): void {
  const { status, code } = safeSuppressionErrorDetails(input.error)
  process.stderr.write(`${JSON.stringify({
    event: "application_suppression_rpc",
    operation_name: "application_suppression_check",
    outcome: input.outcome,
    attempt_number: input.attempt,
    max_attempts: input.maxAttempts,
    safe_http_status: status,
    safe_error_code: code,
    retryable: input.retryable,
    retry_delay_ms: input.retryDelayMs,
    operation_duration_ms: Math.max(0, Math.round(input.now() - input.startedAt)),
    retries_exhausted: input.outcome === "retries_exhausted",
  })}\n`)
}

export class SupabaseDiscoveryStore implements DiscoveryStore {
  physicalIdentityMode: "canonical" | "legacy_compatibility" | "unknown" = "unknown"

  private static readonly candidateTraceWriteBudgetMs = 15_000
  private static readonly candidateTraceRequestTimeoutMs = 8_000
  private static readonly candidateTraceCleanupBudgetMs = 3_000
  private static readonly suppressionMaxAttempts = 3
  private static readonly suppressionOperationDeadlineMs = 8_000
  private static readonly suppressionAttemptTimeoutMs = 3_000
  private static readonly suppressionBackoffBaseMs = 100
  private static readonly suppressionBackoffJitterMs = 50
  private readonly suppressionRetryDependencies: SuppressionRetryDependencies

  constructor(
    private readonly url: string,
    private readonly secret: string,
    private readonly now: () => number = () => performance.now(),
    retryDependencies?: Partial<SuppressionRetryDependencies>,
  ) {
    this.suppressionRetryDependencies = {
      now: retryDependencies?.now ?? (() => performance.now()),
      sleep: retryDependencies?.sleep ?? ((durationMs) => new Promise((resolve) => setTimeout(resolve, durationMs))),
      random: retryDependencies?.random ?? Math.random,
      timeoutSignal: retryDependencies?.timeoutSignal ?? ((durationMs) => AbortSignal.timeout(durationMs)),
    }
  }

  private async requestSuppressionRpc(path: string, body: Record<string, unknown>, allowMissingSchemaFallback = false): Promise<boolean> {
    const retry = this.suppressionRetryDependencies
    const startedAt = retry.now()
    const deadline = startedAt + SupabaseDiscoveryStore.suppressionOperationDeadlineMs
    let lastError: unknown

    for (let attempt = 1; attempt <= SupabaseDiscoveryStore.suppressionMaxAttempts; attempt += 1) {
      const remainingMs = deadline - retry.now()
      if (remainingMs <= 0) {
        const error = lastError ?? new Error("Suppression RPC operation deadline exceeded")
        logSuppressionDiagnostic({
          outcome: "retries_exhausted", attempt: attempt - 1, maxAttempts: SupabaseDiscoveryStore.suppressionMaxAttempts,
          error, retryable: true, retryDelayMs: 0, startedAt, now: retry.now,
        })
        throw error
      }

      try {
        const result = await this.request(path, {
          method: "POST",
          body: jsonBody(body),
          signal: retry.timeoutSignal(Math.min(SupabaseDiscoveryStore.suppressionAttemptTimeoutMs, remainingMs)),
        })
        if (typeof result !== "boolean") throw new Error("Suppression RPC returned a non-boolean result")
        if (attempt > 1 && lastError) {
          logSuppressionDiagnostic({
            outcome: "transient_error_recovered", attempt, maxAttempts: SupabaseDiscoveryStore.suppressionMaxAttempts,
            error: lastError, retryable: true, retryDelayMs: 0, startedAt, now: retry.now,
          })
        }
        return result
      } catch (error) {
        lastError = error
        const retryable = isRetryableSuppressionError(error)
        if (!retryable) {
          if (!(allowMissingSchemaFallback && isMissingPhase1ESchema(error))) {
            logSuppressionDiagnostic({
              outcome: "permanent_nonretryable_error", attempt, maxAttempts: SupabaseDiscoveryStore.suppressionMaxAttempts,
              error, retryable: false, retryDelayMs: 0, startedAt, now: retry.now,
            })
          }
          throw error
        }
        if (attempt === SupabaseDiscoveryStore.suppressionMaxAttempts) {
          logSuppressionDiagnostic({
            outcome: "retries_exhausted", attempt, maxAttempts: SupabaseDiscoveryStore.suppressionMaxAttempts,
            error, retryable: true, retryDelayMs: 0, startedAt, now: retry.now,
          })
          throw error
        }

        const exponentialDelay = SupabaseDiscoveryStore.suppressionBackoffBaseMs * (2 ** (attempt - 1))
        const retryDelayMs = Math.round(exponentialDelay + retry.random() * SupabaseDiscoveryStore.suppressionBackoffJitterMs)
        if (retry.now() + retryDelayMs >= deadline) {
          logSuppressionDiagnostic({
            outcome: "retries_exhausted", attempt, maxAttempts: SupabaseDiscoveryStore.suppressionMaxAttempts,
            error, retryable: true, retryDelayMs: 0, startedAt, now: retry.now,
          })
          throw error
        }
        logSuppressionDiagnostic({
          outcome: "retrying", attempt, maxAttempts: SupabaseDiscoveryStore.suppressionMaxAttempts,
          error, retryable: true, retryDelayMs, startedAt, now: retry.now,
        })
        await retry.sleep(retryDelayMs)
      }
    }
    throw lastError
  }

  async detectPhysicalIdentityMode(userId: string): Promise<"canonical" | "legacy_compatibility"> {
    try {
      const result = await this.request("/rest/v1/rpc/is_suppressed_job", {
        method: "POST",
        body: jsonBody({ p_user_id: userId, p_job_id: 0 }),
      })
      if (typeof result !== "boolean") throw new Error("Physical identity capability probe returned an unexpected value")
      this.physicalIdentityMode = "canonical"
    } catch (error) {
      if (!isMissingPhase1ESchema(error)) throw error
      this.physicalIdentityMode = "legacy_compatibility"
    }
    return this.physicalIdentityMode
  }

  private async request(path: string, init: RequestInit = {}, expectedStatuses?: number[]): Promise<any> {
    const response = await fetch(`${this.url.replace(/\/$/, "")}${path}`, {
      ...init,
      headers: {
        apikey: this.secret,
        Authorization: `Bearer ${this.secret}`,
        "Content-Type": "application/json",
        ...(init.headers ?? {}),
      },
    })
    const body = await response.text()
    recordPostgrestResponse(init.method ?? "GET", path, response.status, body)
    if (!response.ok || (expectedStatuses && !expectedStatuses.includes(response.status))) {
      let code: string | undefined
      let databaseMessage: string | undefined
      try {
        const parsed = JSON.parse(body)
        code = parsed?.code
        databaseMessage = typeof parsed?.message === "string" ? parsed.message : undefined
      } catch { /* Keep response details private. */ }
      const method = (init.method ?? "GET").toUpperCase()
      const pathname = path.split("?", 1)[0]
      const table = pathname.includes("/rpc/")
        ? `jobs via rpc/${pathname.split("/rpc/")[1] ?? "unknown"}`
        : pathname.split("/").filter(Boolean).at(-1) ?? "unknown"
      throw new SupabaseRequestError(response.status, code, databaseMessage, method, table, safeDatabaseConstraint(databaseMessage))
    }
    return body ? JSON.parse(body) : null
  }

  async getActiveSearchProfile(userId: string): Promise<SearchProfileRecord> {
    if (!userId.trim()) throw new Error("userId is required to load a SearchProfile")
    const params = new URLSearchParams({ select: "*", is_active: "eq.true", order: "id" })
    params.set("user_id", `eq.${userId}`)
    const rows = await this.request(`/rest/v1/search_profiles?${params}`) as SearchProfileRecord[]
    if (rows.length !== 1) throw new Error(`Expected exactly one active SearchProfile; found ${rows.length}`)
    return rows[0]
  }

  async createSearchRun(input: { profile: SearchProfileRecord; mode: DiscoveryMode; startedAt: string }): Promise<number> {
    const rows = await this.request("/rest/v1/search_runs", {
      method: "POST",
      headers: { Prefer: "return=representation" },
      body: jsonBody({ user_id: input.profile.user_id, search_profile_id: input.profile.id, search_profile_snapshot: input.profile, discovery_mode: input.mode, started_at: input.startedAt, status: "running", stats: {} }),
    }) as Array<{ id: number }>
    return rows[0].id
  }

  async loadJobs(): Promise<Array<Record<string, unknown>>> {
    const jobs: Array<Record<string, unknown>> = []
    const pageSize = 500
    let lastId = 0
    while (true) {
      const params = new URLSearchParams({
        select: "id,source,source_job_id,source_url,application_url,company,title,location,remote_scope,employment_type,description,description_kind,posted_at,availability_status",
        order: "id.asc",
        limit: String(pageSize),
        id: `gt.${lastId}`,
      })
      const page = await this.request(`/rest/v1/jobs?${params}`) as Array<Record<string, unknown>>
      if (!Array.isArray(page)) throw new Error("Jobs query returned an invalid page")
      for (const row of page) {
        const id = Number(row.id)
        if (!Number.isSafeInteger(id) || id <= lastId) throw new Error("Jobs query returned unordered or invalid IDs")
        jobs.push(row)
        lastId = id
      }
      if (page.length < pageSize) return jobs
    }
  }

  async loadJobsByIds(ids: number[]): Promise<Array<Record<string, unknown>>> {
    if (!ids.length || ids.length > 30 || ids.some((id) => !Number.isSafeInteger(id) || id <= 0)) {
      throw new Error("Select between 1 and 30 valid job IDs")
    }
    const params = new URLSearchParams({ select: "*", id: `in.(${ids.join(",")})`, limit: String(ids.length) })
    const rows = await this.request(`/rest/v1/jobs?${params}`) as Array<Record<string, unknown>>
    if (!Array.isArray(rows)) throw new Error("Selected jobs query returned an invalid result")
    return rows
  }

  async closeAtsJobs(closedJobs: HistoricalJob[]): Promise<{ closed: number; errors: string[] }> {
    let closed = 0
    const errors: string[] = []
    for (const historical of closedJobs) {
      const provider = historical.ats?.provider
      const requisitionId = historical.ats?.requisitionId
      if (!provider || !requisitionId) continue
      const params = new URLSearchParams({
        select: "id,source_url,application_url",
        source: `eq.${provider}`,
        source_job_id: `eq.${requisitionId}`,
      })
      try {
        if (this.physicalIdentityMode === "canonical" && historical.ats?.companyIdentifier) {
          const observationParams = new URLSearchParams({
            select: "id,job_id,discovery_context",
            ats_provider: `eq.${provider}`,
            ats_board_id: `eq.${historical.ats.companyIdentifier}`,
            ats_requisition_id: `eq.${requisitionId}`,
          })
          const observations = await this.request(`/rest/v1/job_source_observations?${observationParams}`) as Array<{ id: number; job_id: number | null; discovery_context?: Record<string, unknown> }>
          for (const observation of observations) {
            await this.request(`/rest/v1/job_source_observations?id=eq.${observation.id}`, {
              method: "PATCH",
              headers: { Prefer: "return=minimal" },
              body: jsonBody({
                observed_lifecycle_status: "expired",
                discovery_context: {
                  ...(observation.discovery_context ?? {}),
                  board_absence_verified_at: historical.closedAt ?? historical.updatedAt,
                  complete_board_snapshot: true,
                },
              }),
            })
            const canonicalJobs = await this.request(`/rest/v1/jobs?select=id&canonical_lifecycle_observation_id=eq.${observation.id}`) as Array<{ id: number }>
            for (const job of canonicalJobs) {
              await this.request(`/rest/v1/jobs?id=eq.${job.id}`, {
                method: "PATCH",
                headers: { Prefer: "return=minimal" },
                body: jsonBody({ availability_status: "expired" }),
              })
              closed += 1
            }
          }
          continue
        }
        const rows = await this.request(`/rest/v1/jobs?${params}`) as Array<{ id: number; source_url?: string | null; application_url?: string | null }>
        const expectedUrls = new Set([historical.canonicalUrl, historical.applicationUrl].filter((value): value is string => Boolean(value)).map((value) => normalizeCacheUrl(value)))
        const exactRows = rows.filter((row) => [row.source_url, row.application_url]
          .some((value) => typeof value === "string" && expectedUrls.has(normalizeCacheUrl(value))))
        for (const row of exactRows) {
          await this.request(`/rest/v1/jobs?id=eq.${row.id}`, {
            method: "PATCH",
            headers: { Prefer: "return=minimal" },
            body: jsonBody({ availability_status: "expired" }),
          })
          closed += 1
        }
      } catch (error) {
        errors.push(`${provider}/${requisitionId}: ${error instanceof Error ? error.message : String(error)}`)
      }
    }
    return { closed, errors }
  }

  async isSuppressed(input: { userId: string; job: DiscoveredJob; jobId?: number | string }): Promise<boolean> {
    if (input.jobId !== undefined) {
      try {
        return await this.requestSuppressionRpc("/rest/v1/rpc/is_suppressed_job", {
          p_user_id: input.userId,
          p_job_id: input.jobId,
        }, true)
      } catch (error) {
        if (!isMissingPhase1ESchema(error)) throw error
        this.physicalIdentityMode = "legacy_compatibility"
      }
    }
    return this.requestSuppressionRpc("/rest/v1/rpc/is_suppressed_role", {
      p_user_id: input.userId,
      p_company: input.job.company,
      p_title: input.job.title,
      p_source: input.job.source,
      p_source_job_id: input.job.sourceJobId,
      p_source_url: input.job.sourceUrl ?? input.job.applicationUrl,
    })
  }

  async upsertJob(input: { job: DiscoveredJob; existing: Record<string, unknown> | undefined; now: string; context?: Record<string, unknown> }): Promise<{ id: number | null; created: boolean; availabilityStatus?: string; identityConflict?: boolean; physicalIdentityMode?: "canonical" | "legacy_compatibility" }> {
    const job = input.job
    const payload = mergePersistedJobPayload(job, input.existing ?? {}, input.now)
    const identityRaw: NormalizedJob = {
      ...job.raw, source: job.source, portal: job.source, sourceJobId: job.sourceJobId ?? undefined,
      sourceUrl: job.sourceUrl ?? undefined, applicationUrl: job.applicationUrl ?? undefined,
      title: job.title, company: job.company, location: job.location ?? undefined,
      remoteScope: job.remoteScope ?? undefined, employmentType: job.employmentType ?? undefined,
      description: job.description ?? undefined, validation: job.validation,
    }
    const observation = storageObservation(sourceObservationFor(identityRaw, job.source), input.context)
    try {
      const result = await this.request("/rest/v1/rpc/resolve_job_source_observation", {
        method: "POST",
        body: jsonBody({ p_observation: observation, p_job_payload: payload, p_observed_at: input.now }),
      }) as { job_id: number; created: boolean; state: string; availability_status?: string }
      this.physicalIdentityMode = "canonical"
      if (result.state === "conflict" || !result.job_id) return { id: null, created: false, identityConflict: true }
      return { id: result.job_id, created: result.created, availabilityStatus: result.availability_status, physicalIdentityMode: "canonical" }
    } catch (error) {
      if (isJobSourceUrlCollision(error)) {
        this.physicalIdentityMode = "canonical"
        return { id: null, created: false, identityConflict: true, physicalIdentityMode: "canonical" }
      }
      if (!isMissingPhase1ESchema(error)) throw error
      this.physicalIdentityMode = "legacy_compatibility"
      try {
        return { ...await this.upsertLegacyJob(payload, input.existing), physicalIdentityMode: "legacy_compatibility" }
      } catch (legacyError) {
        if (!isJobSourceUrlCollision(legacyError)) throw legacyError
        return { id: null, created: false, identityConflict: true, physicalIdentityMode: "legacy_compatibility" }
      }
    }
  }

  private async upsertLegacyJob(payload: Record<string, unknown>, existing?: Record<string, unknown>): Promise<{ id: number | null; created: boolean }> {
    if (existing?.id !== undefined && existing.id !== null) {
      const params = new URLSearchParams({ id: `eq.${existing.id}` })
      const { description, description_kind, ...jobFields } = payload
      await this.request(`/rest/v1/jobs?${params}`, {
        method: "PATCH",
        headers: { Prefer: "return=minimal" },
        body: jsonBody(jobFields),
      })
      // `existing` was loaded before discovery. A user can save a full JD while
      // the run is in progress, so never let a stale discovery snapshot replace
      // a full description. The filter makes this check atomic with the write.
      if (typeof description === "string" && typeof description_kind === "string") {
        const descriptionParams = new URLSearchParams({
          id: `eq.${existing.id}`,
          description_kind: "neq.full",
        })
        await this.request(`/rest/v1/jobs?${descriptionParams}`, {
          method: "PATCH",
          headers: { Prefer: "return=minimal" },
          body: jsonBody({ description, description_kind }),
        })
      }
      return { id: Number(existing.id), created: false }
    }
    const rows = await this.request("/rest/v1/jobs", {
      method: "POST",
      headers: { Prefer: "return=representation" },
      body: jsonBody(payload),
    }) as Array<{ id: number }>
    return { id: rows[0]?.id ?? null, created: true }
  }

  async associateRunJob(input: { runId: number | string; jobId: number | string; outcome: AssociationOutcome; context: Record<string, unknown> }): Promise<void> {
    await this.request("/rest/v1/search_run_jobs", { method: "POST", headers: { Prefer: "resolution=merge-duplicates,return=minimal" }, body: jsonBody({ search_run_id: input.runId, job_id: input.jobId, discovered_at: new Date().toISOString(), discovery_context: { outcome: input.outcome, ...input.context } }) })
  }

  async associateRunJobs(inputs: Array<{ runId: number | string; jobId: number | string; outcome: AssociationOutcome; context: Record<string, unknown> }>): Promise<void> {
    const chunkSize = 50
    for (let offset = 0; offset < inputs.length; offset += chunkSize) {
      const rows = inputs.slice(offset, offset + chunkSize).map((input) => ({
        search_run_id: input.runId,
        job_id: input.jobId,
        discovered_at: new Date().toISOString(),
        discovery_context: { outcome: input.outcome, ...input.context },
      }))
      await this.request("/rest/v1/search_run_jobs", {
        method: "POST",
        headers: { Prefer: "resolution=merge-duplicates,return=minimal" },
        body: jsonBody(rows),
      })
    }
  }

  async persistCandidateTraces(records: CandidateTraceRecord[]): Promise<CandidateTracePersistenceResult> {
    const chunkSize = 200
    const diagnostics = emptyCandidateTraceWriteStats(records.length)
    const startedAt = performance.now()
    const batches = Array.from({ length: Math.ceil(records.length / chunkSize) }, (_, index) =>
      records.slice(index * chunkSize, (index + 1) * chunkSize))
    diagnostics.batches_prepared = batches.length
    const deadline = this.now() + SupabaseDiscoveryStore.candidateTraceWriteBudgetMs
    for (const [index, batch] of batches.entries()) {
      const remainingMs = deadline - this.now()
      if (remainingMs <= 0) {
        diagnostics.write_budget_exhausted = true
        diagnostics.write_failure_kind = "budget_exhausted"
        diagnostics.records_not_attempted = records.length - diagnostics.records_persisted
        diagnostics.records_skipped_due_budget = diagnostics.records_not_attempted
        diagnostics.batches_not_attempted = batches.length - index
        break
      }
      const requestTimeoutMs = Math.min(
        SupabaseDiscoveryStore.candidateTraceRequestTimeoutMs,
        remainingMs,
      )
      diagnostics.batches_attempted += 1
      try {
        await this.request("/rest/v1/discovery_candidate_traces?on_conflict=search_run_id,candidate_identity", {
          method: "POST",
          signal: AbortSignal.timeout(requestTimeoutMs),
          headers: { Prefer: "resolution=merge-duplicates,return=minimal" },
          body: jsonBody(batch),
        }, [200, 201, 204])
        diagnostics.batches_succeeded += 1
        diagnostics.records_persisted += batch.length
      } catch (error) {
        diagnostics.batches_failed += 1
        const unattemptedRecords = records.length - diagnostics.records_persisted - batch.length
        diagnostics.records_not_attempted = unattemptedRecords
        diagnostics.records_skipped_after_failure = unattemptedRecords
        diagnostics.batches_not_attempted = batches.length - index - 1

        if (error instanceof SupabaseRequestError) {
          diagnostics.write_http_status = error.status
          if (error.code && /^[A-Za-z0-9_-]{1,16}$/.test(error.code)) diagnostics.write_error_code = error.code
          if (error.status >= 500 || (error.status >= 200 && error.status < 300)) {
            diagnostics.records_outcome_unknown = batch.length
            diagnostics.write_failure_kind = error.status >= 500 ? "http_5xx" : "http_unexpected"
          } else {
            diagnostics.records_failed_write = batch.length
            diagnostics.write_failure_kind = "http_4xx"
          }
        } else if (error instanceof Error && ["TimeoutError", "AbortError"].includes(error.name)) {
          diagnostics.records_outcome_unknown = batch.length
          diagnostics.write_budget_exhausted = remainingMs <= SupabaseDiscoveryStore.candidateTraceRequestTimeoutMs
          diagnostics.write_failure_kind = diagnostics.write_budget_exhausted
            ? "budget_exhausted"
            : "request_timeout"
        } else {
          diagnostics.records_outcome_unknown = batch.length
          diagnostics.write_failure_kind = error instanceof TypeError ? "network_error" : "store_error"
        }
        break
      }
    }
    diagnostics.write_duration_ms = Math.max(0, Math.round(performance.now() - startedAt))
    return {
      persisted: diagnostics.records_persisted,
      failures: records.length - diagnostics.records_persisted,
      diagnostics,
    }
  }

  async pruneCandidateTraces(retentionDays: number, limit: number): Promise<number> {
    const deadline = Date.now() + SupabaseDiscoveryStore.candidateTraceCleanupBudgetMs
    const cutoff = new Date(Date.now() - retentionDays * 24 * 60 * 60 * 1000).toISOString()
    const params = new URLSearchParams({ select: "id", observed_at: `lt.${cutoff}`, order: "observed_at.asc", limit: String(Math.min(5000, Math.max(1, Math.floor(limit)))) })
    const selectTimeoutMs = deadline - Date.now()
    if (selectTimeoutMs <= 0) throw new Error("Trace cleanup time budget exhausted")
    const staleRows = await this.request(`/rest/v1/discovery_candidate_traces?${params}`, {
      signal: AbortSignal.timeout(selectTimeoutMs),
    }) as Array<{ id: number }>
    const ids = staleRows.map((row) => row.id).filter((id) => Number.isSafeInteger(id) && id > 0)
    if (!ids.length) return 0
    const deleteParams = new URLSearchParams({ id: `in.(${ids.join(",")})`, observed_at: `lt.${cutoff}`, select: "id" })
    const deleteTimeoutMs = deadline - Date.now()
    if (deleteTimeoutMs <= 0) throw new Error("Trace cleanup time budget exhausted")
    const deleted = await this.request(`/rest/v1/discovery_candidate_traces?${deleteParams}`, {
      method: "DELETE",
      signal: AbortSignal.timeout(deleteTimeoutMs),
      headers: { Prefer: "return=representation" },
    }) as Array<{ id: number }>
    return Array.isArray(deleted) ? deleted.length : 0
  }

  async finishSearchRun(input: { runId: number | string; status: "completed" | "partial" | "failed"; finishedAt: string; stats: DiscoveryStats; errorMessage?: string }): Promise<void> {
    await this.request(`/rest/v1/search_runs?id=eq.${input.runId}`, { method: "PATCH", headers: { Prefer: "return=minimal" }, body: jsonBody({ status: input.status, finished_at: input.finishedAt, stats: input.stats, error_message: input.errorMessage ?? null }) })
  }
}

export async function createSupabaseDiscoveryStoreFromEnv(): Promise<SupabaseDiscoveryStore> {
  const url = process.env.SUPABASE_URL?.trim()
  const secret = process.env.SUPABASE_SECRET_KEY?.trim()
  if (!url || !secret) throw new Error("SUPABASE_URL and SUPABASE_SECRET_KEY are required")
  return new SupabaseDiscoveryStore(url, secret)
}
