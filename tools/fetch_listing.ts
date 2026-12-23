/**
 * Fetch one job listing from a user-supplied URL for the Add Job review form.
 *
 *   bun run tools/fetch_listing.ts --url <listing-url>
 *
 * Tries, in order: the public ATS posting API (Greenhouse, Lever, Ashby,
 * SmartRecruiters), the page's JobPosting JSON-LD, the matching job-source detail
 * CLI (LinkedIn, Remotive, ...), then the page's main text. Every request goes through
 * safe_http so a pasted URL cannot reach private or local addresses. Nothing is
 * written anywhere: the result is printed as JSON for the user to review.
 */

import { spawn } from "node:child_process"
import { resolve } from "node:path"
import { extractJobPostingJsonLd, normalizeCacheUrl } from "./job_availability_validator"
import { readBoundedText, resolveSafeDestination, safeFetch, safeRedirectUrl, type HostResolver, type SafeFetchMock } from "./safe_http"

export type ListingMethod =
  | "source_detail"
  | "greenhouse_api"
  | "lever_api"
  | "ashby_api"
  | "smartrecruiters_api"
  | "json_ld"
  | "page_text"

export type ListingFailureCode = "invalid_url" | "unsafe_url" | "not_found" | "blocked" | "fetch_failed" | "no_listing"

export interface FetchedListing {
  ok: true
  inputUrl: string
  finalUrl: string
  method: ListingMethod
  source: string | null
  title: string | null
  company: string | null
  location: string | null
  employmentType: string | null
  description: string
  applicationUrl: string | null
  closed: boolean
  warnings: string[]
}

export interface ListingFetchFailure {
  ok: false
  inputUrl: string
  code: ListingFailureCode
  reason: string
}

export type ListingFetchResult = FetchedListing | ListingFetchFailure

interface CommandResult {
  code: number | null
  stdout: string
  stderr: string
  timedOut: boolean
}

export interface FetchListingOptions {
  fetchImpl?: SafeFetchMock
  resolveHost?: HostResolver
  runCommand?: (command: string, args: string[], timeoutMs: number) => Promise<CommandResult>
  maxBodyBytes?: number
}

const USER_AGENT = "Mozilla/5.0 (compatible; pairrole-listing-import/1.0; +https://github.com/ogto90/pairrole)"
const DEFAULT_MAX_BODY_BYTES = 3_000_000
const REQUEST_TIMEOUT_MS = 15_000
const SOURCE_CLI_TIMEOUT_MS = 30_000
const MAX_DESCRIPTION_CHARS = 30_000
const MIN_DESCRIPTION_CHARS = 200

/** Job boards with a source CLI whose `detail` command accepts a listing URL. */
const SOURCE_DETAIL_HOSTS: Array<{ host: string; source: string }> = [
  { host: "linkedin.com", source: "linkedin-search" },
  { host: "jobgether.com", source: "jobgether-search" },
  { host: "himalayas.app", source: "himalayas-search" },
  { host: "arbeitnow.com", source: "arbeitnow-search" },
  { host: "jobicy.com", source: "jobicy-search" },
  { host: "remoteok.com", source: "remoteok-search" },
  { host: "remoteok.io", source: "remoteok-search" },
  { host: "remotive.com", source: "remotive-search" },
  { host: "weworkremotely.com", source: "weworkremotely-search" },
  { host: "euremotejobs.com", source: "euremotejobs-search" },
  { host: "freehire.me", source: "freehire-search" },
  { host: "infosecjobboard.com", source: "infosecjobs-search" },
  { host: "reed.co.uk", source: "reed-search" },
]

class HttpStatusError extends Error {
  constructor(readonly status: number) {
    super(`HTTP ${status}`)
  }
}

// ---------------------------------------------------------------------------
// Text helpers

const NAMED_ENTITIES: Record<string, string> = {
  amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", ndash: "–", mdash: "—",
  lsquo: "‘", rsquo: "’", ldquo: "“", rdquo: "”", hellip: "…", bull: "•", middot: "·",
  euro: "€", pound: "£", copy: "©", reg: "®", trade: "™", auml: "ä", ouml: "ö", uuml: "ü",
  Auml: "Ä", Ouml: "Ö", Uuml: "Ü", szlig: "ß", eacute: "é", egrave: "è", aacute: "á", oacute: "ó",
}

export function decodeEntities(value: string): string {
  return value.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (entity, name: string) => {
    if (name[0] === "#") {
      const code = name[1].toLowerCase() === "x" ? Number.parseInt(name.slice(2), 16) : Number.parseInt(name.slice(1), 10)
      return Number.isFinite(code) && code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : entity
    }
    return NAMED_ENTITIES[name] ?? NAMED_ENTITIES[name.toLowerCase()] ?? entity
  })
}

// Built from a string: Semgrep's TypeScript parser rejects "<!--" in a regex literal.
const HTML_COMMENT = new RegExp("<!--[\\s\\S]*?-->", "g")

/** Convert listing HTML to readable plain text, keeping paragraphs and bullets. */
export function htmlToText(value: string): string {
  let html = value
  // Some APIs (Greenhouse) return HTML that is itself entity-escaped.
  if (/&lt;\/?[a-z][a-z0-9]*[\s>/&]/i.test(html) && !/<\/?[a-z][a-z0-9]*[\s>/]/i.test(html)) html = decodeEntities(html)
  const text = html
    .replace(/<(script|style|noscript|svg|template)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, " ")
    .replace(HTML_COMMENT, " ")
    .replace(/<br\s*\/?>/gi, "\n")
    .replace(/<li\b[^>]*>/gi, "\n\u0000")
    .replace(/<\/li\s*>/gi, "\n")
    .replace(/<\/?(?:p|div|section|article|header|footer|h[1-6]|ul|ol|tr|table|blockquote|dd|dt|dl)\b[^>]*>/gi, "\n")
    .replace(/<[^>]+>/g, " ")
  const lines: string[] = []
  let bullet = false
  let inList = false
  for (const raw of decodeEntities(text).split("\n")) {
    let line = raw.replace(/[ \t\u00a0]+/g, " ").trim()
    if (line.startsWith("\u0000")) {
      bullet = true
      line = line.slice(1).trim()
    }
    if (!line) continue
    const isBullet = bullet
    // Paragraph breaks between blocks, but list items stay on consecutive lines.
    if (lines.length && !(isBullet && inList)) lines.push("")
    lines.push(isBullet ? `- ${line}` : line)
    inList = isBullet
    bullet = false
  }
  return lines.join("\n").replace(/\u0000/g, "").trim()
}

function text(value: unknown): string | null {
  if (typeof value === "string") {
    const cleaned = decodeEntities(value).replace(/\s+/g, " ").trim()
    return cleaned || null
  }
  if (typeof value === "number") return String(value)
  return null
}

function richText(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? htmlToText(value) || null : null
}

function joinSections(parts: Array<string | null | undefined>): string {
  return parts.filter((part): part is string => Boolean(part && part.trim())).join("\n\n").trim()
}

export function humanizeSlug(slug: string): string {
  return decodeURIComponent(slug)
    .replace(/[-_.]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .replace(/\b\p{L}/gu, (letter) => letter.toLocaleUpperCase())
}

function bareHost(url: URL): string {
  return url.hostname.toLowerCase().replace(/^www\./, "")
}

function hostMatches(host: string, domain: string): boolean {
  return host === domain || host.endsWith(`.${domain}`)
}

// ---------------------------------------------------------------------------
// HTTP

interface Page {
  status: number
  finalUrl: string
  body: string
}

async function fetchPage(raw: string, options: FetchListingOptions, accept = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"): Promise<Page> {
  let current = new URL(raw)
  for (let redirects = 0; redirects <= 5; redirects++) {
    const response = await safeFetch(current, {
      headers: { "User-Agent": USER_AGENT, Accept: accept, "Accept-Language": "en;q=0.9,*;q=0.5" },
      redirect: "manual",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    }, options.resolveHost, options.fetchImpl)
    const location = response.headers.get("location")
    if ([301, 302, 303, 307, 308].includes(response.status) && location) {
      response.cancel?.()
      current = safeRedirectUrl(current, location)
      continue
    }
    const body = await readBoundedText(response, options.maxBodyBytes ?? DEFAULT_MAX_BODY_BYTES)
    return { status: response.status, finalUrl: current.toString(), body }
  }
  throw new Error("too many redirects")
}

async function fetchJson(raw: string, options: FetchListingOptions): Promise<{ page: Page; json: unknown }> {
  const page = await fetchPage(raw, options, "application/json")
  if (page.status < 200 || page.status >= 300) throw new HttpStatusError(page.status)
  try {
    return { page, json: JSON.parse(page.body) }
  } catch {
    throw new Error("the listing API returned invalid JSON")
  }
}

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

// ---------------------------------------------------------------------------
// ATS posting APIs

export interface AtsListingRef {
  provider: "greenhouse" | "lever" | "ashby" | "smartrecruiters"
  board: string
  id: string
  eu: boolean
}

export function parseAtsListingUrl(raw: string): AtsListingRef | null {
  let url: URL
  try {
    url = new URL(raw)
  } catch {
    return null
  }
  const host = url.hostname.toLowerCase()
  const parts = url.pathname.split("/").filter(Boolean)
  const eu = host.includes(".eu.")
  if (["boards.greenhouse.io", "job-boards.greenhouse.io", "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"].includes(host)) {
    if (parts[0] === "embed") {
      const board = url.searchParams.get("for")
      const id = url.searchParams.get("token")
      return board && id && /^\d+$/.test(id) ? { provider: "greenhouse", board, id, eu } : null
    }
    if (parts.length >= 3 && parts[1] === "jobs" && /^\d+$/.test(parts[2])) return { provider: "greenhouse", board: parts[0], id: parts[2], eu }
    const ghJid = url.searchParams.get("gh_jid")
    if (parts[0] && ghJid && /^\d+$/.test(ghJid)) return { provider: "greenhouse", board: parts[0], id: ghJid, eu }
    return null
  }
  if (host === "jobs.lever.co" || host === "jobs.eu.lever.co") {
    return parts.length >= 2 && /^[0-9a-f-]{36}$/i.test(parts[1]) ? { provider: "lever", board: parts[0], id: parts[1], eu } : null
  }
  if (host === "jobs.ashbyhq.com") {
    return parts.length >= 2 && /^[0-9a-f-]{36}$/i.test(parts[1]) ? { provider: "ashby", board: parts[0], id: parts[1], eu } : null
  }
  if (host === "jobs.smartrecruiters.com" || host === "careers.smartrecruiters.com") {
    const idPart = parts[1] === "job" ? parts[2] : parts[1]
    const id = idPart?.match(/^(\d{6,})/)?.[1]
    return parts[0] && id ? { provider: "smartrecruiters", board: parts[0], id, eu } : null
  }
  return null
}

function success(input: Omit<FetchedListing, "ok" | "warnings" | "closed"> & { closed?: boolean; warnings?: string[] }): FetchedListing {
  const warnings = [...(input.warnings ?? [])]
  let description = input.description
  if (description.length > MAX_DESCRIPTION_CHARS) {
    description = description.slice(0, MAX_DESCRIPTION_CHARS).trimEnd()
    warnings.push(`The description was cut to ${MAX_DESCRIPTION_CHARS.toLocaleString("en")} characters.`)
  }
  if (input.closed) warnings.push("The listing looks closed or expired.")
  return { ok: true, ...input, description, closed: Boolean(input.closed), warnings }
}

async function companyFromPage(raw: string, options: FetchListingOptions): Promise<string | null> {
  try {
    const page = await fetchPage(raw, options)
    if (page.status < 200 || page.status >= 300) return null
    const posting = extractJobPostingJsonLd(page.body)[0]
    const fromJsonLd = posting ? text(record(posting.hiringOrganization).name) : null
    return fromJsonLd ?? metaContent(page.body, "og:site_name")
  } catch {
    return null
  }
}

async function fetchGreenhouse(ref: AtsListingRef, inputUrl: string, options: FetchListingOptions): Promise<FetchedListing> {
  const apiHost = ref.eu ? "boards-api.eu.greenhouse.io" : "boards-api.greenhouse.io"
  const board = encodeURIComponent(ref.board)
  const { page, json } = await fetchJson(`https://${apiHost}/v1/boards/${board}/jobs/${ref.id}`, options)
  const job = record(json)
  let company = text(job.company_name)
  if (!company) {
    try {
      company = text(record((await fetchJson(`https://${apiHost}/v1/boards/${board}`, options)).json).name)
    } catch {
      company = null
    }
  }
  const warnings = company ? [] : ["The company name was guessed from the URL."]
  const offices = Array.isArray(job.offices) ? job.offices.map((office) => text(record(office).name)).filter(Boolean) : []
  return success({
    inputUrl,
    finalUrl: page.finalUrl,
    method: "greenhouse_api",
    source: "greenhouse",
    title: text(job.title),
    company: company ?? humanizeSlug(ref.board),
    location: text(record(job.location).name) ?? (offices.join(", ") || null),
    employmentType: null,
    description: richText(job.content) ?? "",
    applicationUrl: text(job.absolute_url),
    warnings,
  })
}

async function fetchLever(ref: AtsListingRef, inputUrl: string, options: FetchListingOptions): Promise<FetchedListing> {
  const apiHost = ref.eu ? "api.eu.lever.co" : "api.lever.co"
  const { page, json } = await fetchJson(`https://${apiHost}/v0/postings/${encodeURIComponent(ref.board)}/${ref.id}`, options)
  const job = record(json)
  const categories = record(job.categories)
  const lists = Array.isArray(job.lists) ? job.lists.map((item) => {
    const section = record(item)
    const content = richText(section.content)
    return content ? joinSections([text(section.text), content]) : null
  }) : []
  const description = joinSections([
    richText(job.opening) ?? text(job.openingPlain),
    richText(job.description) ?? richText(job.descriptionBody) ?? text(job.descriptionPlain),
    ...lists,
    richText(job.additional) ?? text(job.additionalPlain),
  ])
  const hostedUrl = text(job.hostedUrl)
  const company = hostedUrl ? await companyFromPage(hostedUrl, options) : null
  return success({
    inputUrl,
    finalUrl: page.finalUrl,
    method: "lever_api",
    source: "lever",
    title: text(job.text),
    company: company ?? humanizeSlug(ref.board),
    location: text(categories.location) ?? (Array.isArray(categories.allLocations) ? categories.allLocations.map(text).filter(Boolean).join(", ") || null : null),
    employmentType: text(categories.commitment),
    description,
    applicationUrl: hostedUrl ?? text(job.applyUrl),
    warnings: company ? [] : ["The company name was guessed from the URL."],
  })
}

async function fetchAshby(ref: AtsListingRef, inputUrl: string, options: FetchListingOptions): Promise<FetchedListing> {
  const { page, json } = await fetchJson(`https://api.ashbyhq.com/posting-api/job-board/${encodeURIComponent(ref.board)}`, options)
  const jobs = Array.isArray(record(json).jobs) ? record(json).jobs as unknown[] : []
  const job = record(jobs.find((item) => String(record(item).id ?? "").toLowerCase() === ref.id.toLowerCase()))
  if (!Object.keys(job).length) throw new HttpStatusError(404)
  const jobUrl = text(job.jobUrl) ?? `https://jobs.ashbyhq.com/${ref.board}/${ref.id}`
  const company = await companyFromPage(jobUrl, options)
  const secondary = Array.isArray(job.secondaryLocations)
    ? job.secondaryLocations.map((item) => text(record(item).location)).filter(Boolean) : []
  const location = [text(job.location), ...secondary].filter(Boolean).join(", ") || null
  return success({
    inputUrl,
    finalUrl: page.finalUrl,
    method: "ashby_api",
    source: "ashby",
    title: text(job.title),
    company: company ?? humanizeSlug(ref.board),
    location: job.isRemote === true && location && !/remote/i.test(location) ? `${location} (Remote)` : location,
    employmentType: text(job.employmentType),
    description: richText(job.descriptionHtml) ?? text(job.descriptionPlain) ?? "",
    applicationUrl: jobUrl,
    closed: job.isListed === false,
    warnings: company ? [] : ["The company name was guessed from the URL."],
  })
}

async function fetchSmartRecruiters(ref: AtsListingRef, inputUrl: string, options: FetchListingOptions): Promise<FetchedListing> {
  const { page, json } = await fetchJson(`https://api.smartrecruiters.com/v1/companies/${encodeURIComponent(ref.board)}/postings/${ref.id}`, options)
  const job = record(json)
  const sections = record(record(job.jobAd).sections)
  const section = (key: string): string | null => {
    const value = record(sections[key])
    const body = richText(value.text)
    return body ? joinSections([text(value.title), body]) : null
  }
  const location = record(job.location)
  const place = text(location.fullLocation) ?? ([text(location.city), text(location.region), text(location.country)].filter(Boolean).join(", ") || null)
  return success({
    inputUrl,
    finalUrl: page.finalUrl,
    method: "smartrecruiters_api",
    source: "smartrecruiters",
    title: text(job.name),
    company: text(record(job.company).name) ?? humanizeSlug(ref.board),
    location: location.remote === true ? [place, "Remote"].filter(Boolean).join(" · ") : place,
    employmentType: text(record(job.typeOfEmployment).label),
    description: joinSections([section("companyDescription"), section("jobDescription"), section("qualifications"), section("additionalInformation")]),
    applicationUrl: text(job.postingUrl) ?? text(job.applyUrl),
    closed: job.active === false,
  })
}

// ---------------------------------------------------------------------------
// Job-source detail CLIs

function sourceForHost(url: URL): string | null {
  const host = bareHost(url)
  return SOURCE_DETAIL_HOSTS.find((entry) => hostMatches(host, entry.host))?.source ?? null
}

async function defaultRunCommand(command: string, args: string[], timeoutMs: number): Promise<CommandResult> {
  return await new Promise((resolvePromise) => {
    const child = spawn(command, args, { stdio: ["ignore", "pipe", "pipe"] })
    let stdout = ""
    let stderr = ""
    let timedOut = false
    const timer = setTimeout(() => {
      timedOut = true
      child.kill("SIGKILL")
    }, timeoutMs)
    child.stdout.on("data", (chunk) => { stdout += chunk })
    child.stderr.on("data", (chunk) => { stderr += chunk })
    child.on("error", (error) => {
      clearTimeout(timer)
      resolvePromise({ code: null, stdout, stderr: stderr || error.message, timedOut })
    })
    child.on("close", (code) => {
      clearTimeout(timer)
      resolvePromise({ code, stdout, stderr, timedOut })
    })
  })
}

async function fetchFromSourceCli(source: string, inputUrl: string, options: FetchListingOptions): Promise<FetchedListing> {
  const cli = resolve(import.meta.dir, "..", ".agents", "skills", source, "cli", "src", "cli.ts")
  const run = options.runCommand ?? defaultRunCommand
  const result = await run(process.execPath || "bun", ["run", cli, "detail", inputUrl, "--format", "json"], SOURCE_CLI_TIMEOUT_MS)
  if (result.timedOut) throw new Error(`${source} did not answer in time`)
  if (result.code !== 0) {
    const message = result.stderr || result.stdout
    if (/NOT_FOUND|not found|404/i.test(message)) throw new HttpStatusError(404)
    if (/429|rate/i.test(message)) throw new HttpStatusError(429)
    throw new Error(`${source} could not read this listing`)
  }
  let job: Record<string, unknown>
  try {
    job = record(JSON.parse(result.stdout))
  } catch {
    throw new Error(`${source} returned an unreadable listing`)
  }
  const description = typeof job.description === "string" && /<\/?[a-z][a-z0-9]*[\s>/]/i.test(job.description)
    ? richText(job.description) : (typeof job.description === "string" ? job.description.trim() : null)
  const employment = Array.isArray(job.jobType) ? job.jobType.map(text).filter(Boolean).join(", ") : text(job.employmentType) ?? text(job.jobType)
  return success({
    inputUrl,
    finalUrl: text(job.url) ?? inputUrl,
    method: "source_detail",
    source,
    title: text(job.title),
    company: text(job.company) ?? text(job.companyName),
    location: text(job.location),
    employmentType: employment || null,
    description: description ?? "",
    applicationUrl: text(job.applicationUrl) ?? text(job.applyUrl) ?? text(job.url),
    closed: job.isActive === false,
  })
}

// ---------------------------------------------------------------------------
// Generic pages: JobPosting JSON-LD, then the page's main text

function metaContent(html: string, property: string): string | null {
  const escaped = property.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")
  const tags = html.match(new RegExp(`<meta\\b[^>]*(?:property|name)=["']${escaped}["'][^>]*>`, "i"))
  const content = tags?.[0].match(/\bcontent=["']([^"']*)["']/i)?.[1]
  return content ? text(content) : null
}

function sameUrl(left: string, right: string): boolean {
  try {
    return normalizeCacheUrl(left) === normalizeCacheUrl(right)
  } catch {
    return false
  }
}

function pickPosting(postings: Record<string, unknown>[], urls: string[]): Record<string, unknown> | undefined {
  if (postings.length <= 1) return postings[0]
  const byUrl = postings.filter((posting) => {
    const candidates = [posting.url, record(posting.mainEntityOfPage)["@id"], posting.mainEntityOfPage, posting["@id"]]
      .filter((value): value is string => typeof value === "string")
    return candidates.some((candidate) => urls.some((url) => sameUrl(candidate, url)))
  })
  return byUrl.length === 1 ? byUrl[0] : undefined
}

function addressText(value: unknown): string | null {
  if (typeof value === "string") return text(value)
  if (Array.isArray(value)) return value.map(addressText).filter(Boolean).join("; ") || null
  const obj = record(value)
  const address = record(obj.address)
  if (Object.keys(address).length) {
    const country = typeof address.addressCountry === "string" ? address.addressCountry : text(record(address.addressCountry).name)
    return [text(address.addressLocality), text(address.addressRegion), text(country)].filter(Boolean).join(", ") || null
  }
  return text(obj.name)
}

function jsonLdListing(posting: Record<string, unknown>, inputUrl: string, page: Page): FetchedListing {
  const remote = String(posting.jobLocationType ?? "").toUpperCase().includes("TELECOMMUTE")
  const place = addressText(posting.jobLocation)
  const applicantRegions = addressText(posting.applicantLocationRequirements)
  const location = remote
    ? ["Remote", applicantRegions ?? place].filter(Boolean).join(" · ")
    : place ?? applicantRegions
  const employment = Array.isArray(posting.employmentType) ? posting.employmentType.map(text).filter(Boolean).join(", ") : text(posting.employmentType)
  const validThrough = typeof posting.validThrough === "string" ? Date.parse(posting.validThrough) : Number.NaN
  return success({
    inputUrl,
    finalUrl: page.finalUrl,
    method: "json_ld",
    source: null,
    title: text(posting.title),
    company: text(record(posting.hiringOrganization).name) ?? text(posting.hiringOrganization) ?? metaContent(page.body, "og:site_name"),
    location,
    employmentType: employment ? employment.replace(/_/g, " ").toLowerCase() : null,
    description: richText(posting.description) ?? "",
    applicationUrl: text(posting.url) ?? page.finalUrl,
    closed: Number.isFinite(validThrough) && validThrough < Date.now(),
  })
}

function mainHtml(html: string): string {
  for (const tag of ["main", "article"]) {
    const match = html.match(new RegExp(`<${tag}\\b[^>]*>([\\s\\S]*?)<\\/${tag}>`, "i"))
    if (match && htmlToText(match[1]).length >= MIN_DESCRIPTION_CHARS) return match[1]
  }
  return html.match(/<body\b[^>]*>([\s\S]*)<\/body>/i)?.[1] ?? html
}

function pageTextListing(inputUrl: string, page: Page): FetchedListing | null {
  const description = htmlToText(mainHtml(page.body))
  if (description.length < MIN_DESCRIPTION_CHARS) return null
  const h1 = page.body.match(/<h1\b[^>]*>([\s\S]*?)<\/h1>/i)?.[1]
  const pageTitle = page.body.match(/<title\b[^>]*>([\s\S]*?)<\/title>/i)?.[1]
  return success({
    inputUrl,
    finalUrl: page.finalUrl,
    method: "page_text",
    source: null,
    title: (h1 ? text(htmlToText(h1)) : null) ?? metaContent(page.body, "og:title") ?? (pageTitle ? text(pageTitle) : null),
    company: metaContent(page.body, "og:site_name"),
    location: null,
    employmentType: null,
    description,
    applicationUrl: page.finalUrl,
    warnings: ["This page has no structured job data. The description is the page's text: remove anything that isn't part of the job."],
  })
}

interface GenericPageResult {
  jsonLd: FetchedListing | null
  pageText: FetchedListing | null
}

async function fetchGenericPage(inputUrl: string, options: FetchListingOptions): Promise<GenericPageResult> {
  const page = await fetchPage(inputUrl, options)
  if (page.status < 200 || page.status >= 300) throw new HttpStatusError(page.status)
  const posting = pickPosting(extractJobPostingJsonLd(page.body), [inputUrl, page.finalUrl])
  return {
    jsonLd: posting ? jsonLdListing(posting, inputUrl, page) : null,
    pageText: pageTextListing(inputUrl, page),
  }
}

// ---------------------------------------------------------------------------
// Entry point

function failure(inputUrl: string, code: ListingFailureCode, reason: string): ListingFetchFailure {
  return { ok: false, inputUrl, code, reason }
}

function failureFromError(inputUrl: string, error: unknown): ListingFetchFailure {
  if (error instanceof HttpStatusError) {
    if (error.status === 404 || error.status === 410) return failure(inputUrl, "not_found", "The listing was not found. It may have been taken down.")
    if (error.status === 401 || error.status === 403 || error.status === 429) {
      return failure(inputUrl, "blocked", "The site refused the request (it may need a login or block automated access).")
    }
    return failure(inputUrl, "fetch_failed", `The site answered with HTTP ${error.status}.`)
  }
  const message = error instanceof Error ? error.message : String(error)
  if (/non-public|local\/internal|credentials|unsupported URL scheme/i.test(message)) {
    return failure(inputUrl, "unsafe_url", "This URL points to a private or unsupported address.")
  }
  if (/timeout|abort/i.test(message)) return failure(inputUrl, "fetch_failed", "The site took too long to answer.")
  if (/did not resolve|ENOTFOUND|EAI_AGAIN/i.test(message)) return failure(inputUrl, "fetch_failed", "The site's address could not be found.")
  return failure(inputUrl, "fetch_failed", `The listing could not be fetched: ${message}`)
}

function usable(listing: FetchedListing | null): listing is FetchedListing {
  return Boolean(listing && listing.description.length >= MIN_DESCRIPTION_CHARS)
}

export async function fetchListing(raw: string, options: FetchListingOptions = {}): Promise<ListingFetchResult> {
  const inputUrl = raw.trim()
  let url: URL
  try {
    url = new URL(inputUrl)
  } catch {
    return failure(inputUrl, "invalid_url", "Enter a complete http:// or https:// listing URL.")
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return failure(inputUrl, "invalid_url", "Enter a complete http:// or https:// listing URL.")
  try {
    await resolveSafeDestination(inputUrl, options.resolveHost)
  } catch (error) {
    return failureFromError(inputUrl, error)
  }

  let firstError: unknown = null
  const attempt = async (step: () => Promise<FetchedListing | null>): Promise<FetchedListing | null> => {
    try {
      return await step()
    } catch (error) {
      // A missing listing is final; other errors fall through to the next method.
      if (error instanceof HttpStatusError && (error.status === 404 || error.status === 410)) throw error
      firstError ??= error
      return null
    }
  }

  try {
    const ats = parseAtsListingUrl(inputUrl)
    if (ats) {
      const fetcher = { greenhouse: fetchGreenhouse, lever: fetchLever, ashby: fetchAshby, smartrecruiters: fetchSmartRecruiters }[ats.provider]
      const listing = await attempt(() => fetcher(ats, inputUrl, options))
      if (usable(listing)) return listing
    }
    // Structured page data is fastest and most reliable; a job-board CLI comes
    // next (LinkedIn needs one), and the page's raw text is the last resort.
    let pageText: FetchedListing | null = null
    const generic = await attempt(async () => {
      const result = await fetchGenericPage(inputUrl, options)
      pageText = result.pageText
      return result.jsonLd
    })
    if (usable(generic)) return generic
    const source = sourceForHost(url)
    if (source) {
      const listing = await attempt(() => fetchFromSourceCli(source, inputUrl, options))
      if (usable(listing)) return listing
    }
    if (usable(pageText)) return pageText
  } catch (error) {
    return failureFromError(inputUrl, error)
  }
  if (firstError) return failureFromError(inputUrl, firstError)
  return failure(inputUrl, "no_listing", "No job description could be found on this page. It may load its content with JavaScript: paste the description instead.")
}

async function main(): Promise<void> {
  const args = process.argv.slice(2)
  const index = args.indexOf("--url")
  const url = index >= 0 ? args[index + 1] : undefined
  if (!url) {
    process.stderr.write("usage: bun run tools/fetch_listing.ts --url <listing-url>\n")
    process.exit(2)
  }
  const result = await fetchListing(url)
  process.stdout.write(`${JSON.stringify(result)}\n`)
}

if (import.meta.main) main().catch((error) => {
  process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`)
  process.exit(1)
})
