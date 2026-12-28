/** Normalizing source listings into discovered jobs, identity keys, merging and small collection helpers. */
import { normalizeCacheUrl, type NormalizedJob } from "./job_availability_validator"
import { classifyJobDescription, isUsableFullJobDescription } from "./job_description_quality"
import { resolveJobMetadata } from "./job_metadata"
import { sourceObservationFor } from "./job_identity"
import { type DescriptionKind, type DiscoveredJob, type DiscoveryMode, type SearchProfileDefinition, type SearchProfileRecord } from "./discovery_types"

export function values(definition: SearchProfileDefinition, snake: keyof SearchProfileDefinition, camel: keyof SearchProfileDefinition): string[] {
  const value = definition[snake] ?? definition[camel]
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string").map((item) => item.trim()).filter(Boolean) : []
}

export function unique(valuesToDeduplicate: string[]): string[] {
  return [...new Set(valuesToDeduplicate.map((value) => value.trim()).filter(Boolean))]
}

export function acquisitionQueries(job: DiscoveredJob): string[] {
  const metadata = job.raw.metadata && typeof job.raw.metadata === "object"
    ? job.raw.metadata as Record<string, unknown>
    : {}
  const queries = metadata.acquisitionQueries
  if (Array.isArray(queries)) return unique(queries.filter((query): query is string => typeof query === "string"))
  const acquisition = metadata.acquisition && typeof metadata.acquisition === "object"
    ? metadata.acquisition as Record<string, unknown>
    : {}
  return typeof acquisition.query === "string" ? [acquisition.query] : []
}

export function queryGroupsForMatches(matchedQueries: string[], targetedQueries: string[]): { queries: string[]; groups: Array<"targeted" | "broad_only"> } {
  const targeted = new Set(targetedQueries)
  const queries = unique(matchedQueries)
  return {
    queries,
    groups: unique(queries.map((query) => targeted.has(query) ? "targeted" : "broad_only")) as Array<"targeted" | "broad_only">,
  }
}

export function consolidateRunJobObservationContexts(contexts: Record<string, unknown>[]): Record<string, unknown> {
  const last = contexts[contexts.length - 1] ?? {}
  return {
    ...last,
    source_observations: contexts.map((item) => item.identity_observation).filter(Boolean),
    observations: contexts,
  }
}

interface WeakDuplicateRowFacts {
  company: string
  title: string
  location: string
  source: string
  sourceJobId: string
  url: string | null
  hasStableIdentity?: boolean
}

// Derived per stored row once; a bucket of identical company/title/location
// rows is otherwise re-normalized for every incoming job (quadratic CPU).
const weakDuplicateRowFacts = new WeakMap<Record<string, unknown>, WeakDuplicateRowFacts>()

function rowFacts(row: Record<string, unknown>): WeakDuplicateRowFacts {
  let facts = weakDuplicateRowFacts.get(row)
  if (!facts) {
    facts = {
      company: normalized(row.company),
      title: normalized(row.title),
      location: normalized(row.location),
      source: normalized(row.source),
      sourceJobId: String(row.source_job_id ?? ""),
      url: normalizedUrl(typeof row.source_url === "string" ? row.source_url : null)
        ?? normalizedUrl(typeof row.application_url === "string" ? row.application_url : null),
    }
    weakDuplicateRowFacts.set(row, facts)
  }
  return facts
}

function rowHasStableIdentity(row: Record<string, unknown>, facts: WeakDuplicateRowFacts): boolean {
  facts.hasStableIdentity ??= sourceObservationFor({
    source: row.source,
    id: row.source_job_id,
    sourceJobId: row.source_job_id,
    sourceUrl: row.source_url,
    applicationUrl: row.application_url,
    title: row.title,
    company: row.company,
    location: row.location,
    sourceType: "unknown",
  } as NormalizedJob, String(row.source ?? "unknown")).identityKeys.length > 0
  return facts.hasStableIdentity
}

export function weakDuplicateCandidates(job: DiscoveredJob, observation: ReturnType<typeof sourceObservationFor>, rows: Record<string, unknown>[]): number[] {
  const incomingHasStableIdentity = observation.identityKeys.length > 0
  const company = normalized(job.company)
  const title = normalized(job.title)
  const location = normalized(job.location)
  const source = normalized(job.source)
  const incomingUrl = normalizedUrl(job.sourceUrl) ?? normalizedUrl(job.applicationUrl)
  return [...new Set(rows.flatMap((row) => {
    if (row.id === undefined || row.id === null || !Number.isFinite(Number(row.id))) return []
    const facts = rowFacts(row)
    if (facts.company !== company || facts.title !== title || facts.location !== location) return []
    const sameSource = facts.source === source
    const sameSourceId = Boolean(job.sourceJobId && facts.sourceJobId === job.sourceJobId)
    const sameSourceUrl = !job.sourceJobId && incomingUrl && incomingUrl === facts.url
    if (sameSource && (sameSourceId || sameSourceUrl)) return []
    if (incomingHasStableIdentity && rowHasStableIdentity(row, facts)) return []
    return [Number(row.id)]
  }))]
}

export function weakDuplicateBucketKey(company: unknown, title: unknown, location: unknown): string {
  return JSON.stringify([normalized(company), normalized(title), normalized(location)])
}

export async function mapWithConcurrency<T, R>(items: T[], limit: number, operation: (item: T) => Promise<R>): Promise<R[]> {
  const results = new Array<R>(items.length)
  let cursor = 0
  const worker = async () => {
    while (cursor < items.length) {
      const index = cursor++
      results[index] = await operation(items[index])
    }
  }
  await Promise.all(Array.from({ length: Math.min(Math.max(1, limit), items.length) }, worker))
  return results
}

/** Deterministic profile terms plus whole-token domain synonyms. */
export function buildSearchQueries(profile: SearchProfileRecord, mode: DiscoveryMode): string[] {
  const definition = profile.definition ?? {}
  const titles = values(definition, "target_titles", "targetTitles")
  const adjacent = values(definition, "target_adjacent_terms", "target_adjacent_terms")
  const families = values(definition, "role_families", "roleFamilies")
  const domains = values(definition, "industries_or_domains", "industriesOrDomains")
  const positive = values(definition, "positive_concepts", "positiveConcepts")
  const precise = unique([...titles, ...values(definition, "target_terms", "targetTerms"), ...positive])
  if (mode === "targeted") return precise.length ? precise : unique(families)
  const broad = unique([...precise, ...adjacent, ...families, ...domains])
  // Swap Security/Cybersecurity only in two-word titles ("Security Engineer" ->
  // "Cybersecurity Engineer"). Longer swaps ("Application Cybersecurity Lead")
  // are not titles employers use, and each extra query is one more request to
  // every portal, which is what trips their burst limits.
  const synonyms = broad.filter((term) => /^(?:security|cybersecurity)\s+\S+$/i.test(term.trim())).map((term) =>
    /\bcybersecurity\b/i.test(term) ? term.replace(/\bcybersecurity\b/gi, "Security") : term.replace(/\bsecurity\b/gi, "Cybersecurity"))
  const mentionsSecurity = broad.some((term) => /\b(?:security|cybersecurity)\b/i.test(term))
  return unique([...broad, ...synonyms, ...(mentionsSecurity ? ["Cybersecurity"] : [])])
}

export function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : ""
}

export function normalized(value: unknown): string {
  return text(value).normalize("NFKC").toLocaleLowerCase().replace(/\s+/g, " ").trim()
}

function urlValue(...valuesToCheck: unknown[]): string | null {
  return valuesToCheck.find((value): value is string => typeof value === "string" && /^https?:\/\//i.test(value.trim()))?.trim() ?? null
}

function sourceId(raw: NormalizedJob): string | null {
  const ats = raw.ats && typeof raw.ats === "object" ? raw.ats as Record<string, unknown> : {}
  return text(ats.requisitionId) || text(raw.sourceJobId) || text(raw.id) || null
}

function descriptionKind(description: string | null): DescriptionKind {
  return classifyJobDescription(description)
}

export function normalizeDiscoveredJob(raw: NormalizedJob, sourceFallback: string): DiscoveredJob | null {
  const source = text(raw.portal ?? raw.source) || sourceFallback
  const metadata = resolveJobMetadata(raw)
  const company = metadata.company || "Unknown company"
  const title = metadata.title || "Untitled role"
  if (!source) return null
  const description = text(raw.description) || null
  return {
    source,
    sourceJobId: sourceId(raw),
    sourceUrl: urlValue(raw.sourceUrl, raw.canonicalUrl, raw.url),
    applicationUrl: urlValue(raw.applicationUrl, raw.applyUrl, raw.url, raw.canonicalUrl),
    company,
    title,
    metadataIssues: metadata.issues,
    location: text(raw.location) || null,
    remoteScope: text(raw.sourceType === "ats"
      ? raw.workplaceType ?? raw.remoteScope ?? raw.remote
      : raw.remoteScope ?? raw.workplaceType ?? raw.remote) || null,
    employmentType: text(raw.employmentType ?? raw.jobType ?? raw.commitment) || null,
    description,
    descriptionKind: descriptionKind(description),
    postedAt: text(raw.postedAt ?? raw.date) || null,
    raw,
    validation: raw.validation,
  }
}

function normalizedUrl(value: string | null): string | null {
  if (!value) return null
  try { return normalizeCacheUrl(value) } catch { return value }
}

type DiscoveryKeyInput = Pick<DiscoveredJob, "source" | "sourceJobId" | "sourceUrl" | "applicationUrl" | "company" | "title" | "location"> & { raw?: NormalizedJob }

// discoveryKey is looked up many times per job across screening, hydration and
// persistence, and each computation derives a full source observation. Reuse
// the key while every input field is still the same value.
const discoveryKeyCache = new WeakMap<object, { inputs: unknown[]; key: string }>()

export function discoveryKey(job: DiscoveryKeyInput): string {
  const inputs = [job.source, job.sourceJobId, job.sourceUrl, job.applicationUrl, job.company, job.title, job.location, job.raw]
  const cached = discoveryKeyCache.get(job)
  if (cached && cached.inputs.every((value, index) => value === inputs[index])) return cached.key
  const key = computeDiscoveryKey(job)
  discoveryKeyCache.set(job, { inputs, key })
  return key
}

function computeDiscoveryKey(job: DiscoveryKeyInput): string {
  const source = normalized(job.source)
  const atsKey = job.raw ? sourceObservationFor(job.raw, job.source).identityKeys.find((key) => key.basis === "ats_requisition")?.key : undefined
  if (job.sourceJobId) return `source:${source}:id:${job.sourceJobId}${atsKey ? `:${atsKey}` : ""}`
  const url = normalizedUrl(job.applicationUrl) ?? normalizedUrl(job.sourceUrl)
  if (url) return `source:${source}:url:${url}`
  return `source:${source}:weak:${normalized(job.company)}:${normalized(job.title)}:${normalized(job.location)}`
}

function quality(job: Pick<DiscoveredJob, "description" | "descriptionKind">): number {
  if (isUsableFullJobDescription(job.description)) return 2
  if (job.descriptionKind === "snippet" || job.description) return 1
  return 0
}

/** Merge duplicate observations without replacing a full description by a snippet. */
export function mergeDiscoveredJobs(jobs: DiscoveredJob[]): DiscoveredJob[] {
  const byKey = new Map<string, DiscoveredJob>()
  for (const job of jobs) {
    const key = discoveryKey(job)
    const existing = byKey.get(key)
    if (!existing) {
      byKey.set(key, job)
      continue
    }
    const winner = quality(job) > quality(existing) ? job : existing
    const description = quality(job) > quality(existing) ? job.description : existing.description
    const winnerMetadata = winner.raw.metadata && typeof winner.raw.metadata === "object" ? winner.raw.metadata as Record<string, unknown> : {}
    const existingMetadata = existing.raw.metadata && typeof existing.raw.metadata === "object" ? existing.raw.metadata as Record<string, unknown> : {}
    const acquisitionQueries = [
      ...(Array.isArray(existingMetadata.acquisitionQueries) ? existingMetadata.acquisitionQueries : []),
      ...(Array.isArray(winnerMetadata.acquisitionQueries) ? winnerMetadata.acquisitionQueries : []),
    ].filter((query): query is string => typeof query === "string")
    byKey.set(key, {
      ...winner,
      description,
      descriptionKind: quality(job) > quality(existing) ? job.descriptionKind : existing.descriptionKind,
      sourceUrl: winner.sourceUrl ?? existing.sourceUrl,
      applicationUrl: winner.applicationUrl ?? existing.applicationUrl,
      location: winner.location ?? existing.location,
      remoteScope: winner.remoteScope ?? existing.remoteScope,
      postedAt: winner.postedAt ?? existing.postedAt,
      raw: {
        ...winner.raw,
        metadata: { ...existingMetadata, ...winnerMetadata, ...(acquisitionQueries.length ? { acquisitionQueries: unique(acquisitionQueries) } : {}) },
      },
    })
  }
  return [...byKey.values()]
}

export function mergePersistedJobPayload(job: DiscoveredJob, current: Record<string, unknown>, now: string): Record<string, unknown> {
  // Lifecycle is sourced only from the independent validation result below.
  // Missing/snippet descriptions describe data completeness, not liveness.
  const payload: Record<string, unknown> = {
    source: job.source,
    source_job_id: job.sourceJobId,
    source_url: job.sourceUrl,
    application_url: job.applicationUrl,
    company: job.company,
    title: job.title,
    location: job.location,
    remote_scope: job.remoteScope,
    employment_type: job.employmentType,
    description: job.description,
    description_kind: job.descriptionKind,
    posted_at: job.postedAt,
  }
  if (current.id !== undefined && current.id !== null) payload.last_seen_at = now
  if (job.validation) {
    payload.availability_status = job.validation.status === "uncertain" ? "unknown" : job.validation.status
  }
  const currentDescription = text(current.description)
  const currentKind = current.description_kind as DescriptionKind
  if (quality(job) < quality({ description: currentDescription || null, descriptionKind: currentKind })) {
    delete payload.description
    delete payload.description_kind
  }
  return payload
}
