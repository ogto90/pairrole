/**
 * Re-check listings in the user's open dashboard queues that discovery has not
 * seen for a while.
 *
 * A listing's availability is otherwise only refreshed when discovery finds it
 * again, an ATS board reports it closed, or the user clicks Retry. Aggregator
 * listings (Jobgether, LinkedIn, ...) that drop out of search results keep
 * their last status, "active", forever, so dead listings collect in the queues
 * and resurface whenever eligibility rules change.
 *
 * Candidates come from the dashboard's own page RPC ("All" view: not handled,
 * not archived, actionable), so the sweep checks exactly what the user sees.
 * When each listing was last re-checked is kept in a local state file, so a
 * listing is not fetched again on every run.
 */

import { mkdir, readFile, rename, writeFile } from "node:fs/promises"
import { dirname } from "node:path"
import { createSupabaseDiscoveryStoreFromEnv } from "./generic_discovery"
import { processJobEvidence } from "./process_pending_job_evidence"

const DAY_MS = 24 * 60 * 60 * 1000
const BATCH_SIZE = 25
const PAGE_SIZE = 50
const STATE_RETENTION_DAYS = 30

export type QueueCard = {
  id: number
  availability_status?: string | null
  last_seen_at?: string | null
  is_manual?: boolean | null
}

export type RevalidationState = Record<string, string>

/** Active, non-manual listings unseen for staleDays and not re-checked within recheckDays; stalest first. */
export function selectStaleCandidates(
  cards: QueueCard[],
  state: RevalidationState,
  options: { now: Date; staleDays: number; recheckDays: number; max: number },
): number[] {
  const seenBefore = options.now.getTime() - options.staleDays * DAY_MS
  const checkedBefore = options.now.getTime() - options.recheckDays * DAY_MS
  const seen = new Set<number>()
  return cards
    .filter((card) => {
      if (seen.has(card.id)) return false
      seen.add(card.id)
      if (card.is_manual || card.availability_status !== "active") return false
      const lastSeen = Date.parse(String(card.last_seen_at ?? ""))
      if (!Number.isFinite(lastSeen) || lastSeen >= seenBefore) return false
      const checked = Date.parse(state[String(card.id)] ?? "")
      return !Number.isFinite(checked) || checked < checkedBefore
    })
    .sort((a, b) => Date.parse(String(a.last_seen_at)) - Date.parse(String(b.last_seen_at)))
    .slice(0, options.max)
    .map((card) => card.id)
}

/** Drop entries old enough that they no longer suppress a re-check. */
export function pruneState(state: RevalidationState, now: Date): RevalidationState {
  const cutoff = now.getTime() - STATE_RETENTION_DAYS * DAY_MS
  return Object.fromEntries(Object.entries(state).filter(([, checkedAt]) => Date.parse(checkedAt) >= cutoff))
}

async function fetchQueueCards(userId: string): Promise<QueueCard[]> {
  const url = process.env.SUPABASE_URL?.trim()?.replace(/\/$/, "")
  const secret = process.env.SUPABASE_SECRET_KEY?.trim()
  if (!url || !secret) throw new Error("SUPABASE_URL and SUPABASE_SECRET_KEY are required")
  const cards: QueueCard[] = []
  for (let page = 1; ; page += 1) {
    const response = await fetch(`${url}/rest/v1/rpc/dashboard_job_page`, {
      method: "POST",
      headers: { apikey: secret, Authorization: `Bearer ${secret}`, "Content-Type": "application/json" },
      body: JSON.stringify({
        p_user_id: userId, p_view: "All", p_score_state: "All", p_minimum_fit: 0, p_search: "",
        p_archive_category: "All", p_work_model: "All", p_page: page, p_page_size: PAGE_SIZE,
        p_failed_fingerprints: {}, p_pending_page: 1,
      }),
    })
    if (!response.ok) throw new Error(`dashboard_job_page failed with HTTP ${response.status}`)
    const body = await response.json() as { items?: QueueCard[]; total_count?: number }
    const items = Array.isArray(body.items) ? body.items : []
    cards.push(...items)
    if (!items.length || cards.length >= Number(body.total_count ?? 0)) return cards
  }
}

async function loadState(path: string): Promise<RevalidationState> {
  try {
    const parsed = JSON.parse(await readFile(path, "utf8"))
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {}
  } catch {
    return {}
  }
}

async function saveState(path: string, state: RevalidationState): Promise<void> {
  await mkdir(dirname(path), { recursive: true })
  const temporary = `${path}.tmp`
  await writeFile(temporary, `${JSON.stringify(state, null, 2)}\n`, { encoding: "utf8", mode: 0o600 })
  await rename(temporary, path)
}

function numberFlag(argv: string[], name: string, fallback: number): number {
  const index = argv.indexOf(name)
  if (index < 0) return fallback
  const value = Number(argv[index + 1])
  if (!Number.isFinite(value) || value < 0) throw new Error(`${name} must be a non-negative number`)
  return value
}

function stringFlag(argv: string[], name: string): string | undefined {
  const index = argv.indexOf(name)
  return index >= 0 ? argv[index + 1]?.trim() : undefined
}

async function main(): Promise<void> {
  const argv = process.argv.slice(2)
  const userId = stringFlag(argv, "--user-id") ?? process.env.PAIRROLE_USER_ID?.trim()
  if (!userId) throw new Error("--user-id or PAIRROLE_USER_ID is required")
  const statePath = stringFlag(argv, "--state-file") ?? ".diagnostics/listing-revalidation.json"
  const dryRun = argv.includes("--dry-run")
  const now = new Date()
  const options = {
    now,
    staleDays: numberFlag(argv, "--stale-days", 3),
    recheckDays: numberFlag(argv, "--recheck-days", 3),
    max: numberFlag(argv, "--max", 75),
  }

  const state = pruneState(await loadState(statePath), now)
  const cards = await fetchQueueCards(userId)
  const candidates = selectStaleCandidates(cards, state, options)
  const summary = {
    stage: "stale_listing_revalidation",
    dryRun,
    queueSize: cards.length,
    candidates: candidates.length,
    checked: 0,
    expired: [] as Array<{ id: unknown; company: string; title: string; reason: string | null }>,
    stillActive: 0,
    inconclusive: 0,
    failedBatches: [] as string[],
  }
  if (dryRun) {
    process.stdout.write(`${JSON.stringify({ ...summary, candidateIds: candidates }, null, 2)}\n`)
    return
  }

  const store = await createSupabaseDiscoveryStoreFromEnv()
  const profile = await store.getActiveSearchProfile(userId)
  for (let start = 0; start < candidates.length; start += BATCH_SIZE) {
    const ids = candidates.slice(start, start + BATCH_SIZE)
    try {
      const { jobs } = await processJobEvidence({ store, profile, userId, ids })
      for (const job of jobs) {
        summary.checked += 1
        if (job.persisted_availability === "expired") {
          summary.expired.push({ id: job.id, company: job.company, title: job.title, reason: job.availability_reason })
        } else if (job.availability === "active") {
          summary.stillActive += 1
        } else {
          summary.inconclusive += 1
        }
      }
      // Record every listing in a completed batch, inconclusive ones too, so
      // a blocked source isn't re-fetched every run; it is retried after
      // recheckDays.
      const checkedAt = new Date().toISOString()
      for (const id of ids) state[String(id)] = checkedAt
      await saveState(statePath, state)
    } catch (error) {
      summary.failedBatches.push(`${ids[0]}…${ids.at(-1)}: ${error instanceof Error ? error.message : String(error)}`)
    }
  }
  process.stdout.write(`${JSON.stringify(summary, null, 2)}\n`)
  if (summary.failedBatches.length && !summary.checked) process.exit(1)
}

if (import.meta.main) main().catch((error) => {
  process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`)
  process.exit(1)
})
