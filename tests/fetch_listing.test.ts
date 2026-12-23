import { describe, expect, test } from "bun:test"
import { fetchListing, htmlToText, humanizeSlug, parseAtsListingUrl, type FetchListingOptions } from "../tools/fetch_listing"

const PUBLIC_IP = "93.184.216.34"
const LONG_JD = "<p>About the role</p><ul><li>Own the secure SDLC for our product teams.</li><li>Build threat models and review designs.</li></ul>"
  + `<p>${"You will partner with engineering to protect customer data and run vulnerability management. ".repeat(4)}</p>`

type Handler = (url: string) => Response | Promise<Response>

function options(handler: Handler, extra: Partial<FetchListingOptions> = {}): FetchListingOptions & { requested: string[] } {
  const requested: string[] = []
  return {
    requested,
    resolveHost: async () => [PUBLIC_IP],
    fetchImpl: async (url) => {
      requested.push(url)
      return await handler(url) as never
    },
    runCommand: async () => ({ code: 1, stdout: "", stderr: "not used", timedOut: false }),
    ...extra,
  }
}

function html(body: string, head = ""): Response {
  return new Response(`<html><head>${head}</head><body>${body}</body></html>`, { status: 200, headers: { "content-type": "text/html" } })
}

function json(value: unknown, status = 200): Response {
  return new Response(JSON.stringify(value), { status, headers: { "content-type": "application/json" } })
}

describe("htmlToText", () => {
  test("keeps paragraphs and bullets and decodes entities", () => {
    expect(htmlToText("<h2>Role</h2><p>Build &amp; ship&nbsp;fast</p><ul><li>One</li><li>Two</li></ul>"))
      .toBe("Role\n\nBuild & ship fast\n\n- One\n- Two")
  })

  test("decodes entity-escaped HTML before stripping tags", () => {
    expect(htmlToText("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;&lt;p&gt;Second&lt;/p&gt;")).toBe("Hello & welcome\n\nSecond")
  })

  test("drops scripts and styles", () => {
    expect(htmlToText("<style>p{}</style><p>Kept</p><script>alert(1)</script>")).toBe("Kept")
  })
})

describe("parseAtsListingUrl", () => {
  test("recognises ATS posting URLs", () => {
    expect(parseAtsListingUrl("https://job-boards.greenhouse.io/vercel/jobs/6093255004")).toEqual({ provider: "greenhouse", board: "vercel", id: "6093255004", eu: false })
    expect(parseAtsListingUrl("https://boards.greenhouse.io/embed/job_app?for=acme&token=123")).toEqual({ provider: "greenhouse", board: "acme", id: "123", eu: false })
    expect(parseAtsListingUrl("https://jobs.eu.lever.co/acme/3b64145a-39a1-41c9-8b65-f8d5c9c1d5b6/apply")).toEqual({ provider: "lever", board: "acme", id: "3b64145a-39a1-41c9-8b65-f8d5c9c1d5b6", eu: true })
    expect(parseAtsListingUrl("https://jobs.ashbyhq.com/secfix/64322bdb-0479-4eb0-b1c0-cc97558c517b")?.provider).toBe("ashby")
    expect(parseAtsListingUrl("https://jobs.smartrecruiters.com/Canva/744000012345678-security-engineer")).toEqual({ provider: "smartrecruiters", board: "Canva", id: "744000012345678", eu: false })
  })

  test("ignores board pages and other hosts", () => {
    expect(parseAtsListingUrl("https://job-boards.greenhouse.io/vercel")).toBeNull()
    expect(parseAtsListingUrl("https://jobs.lever.co/acme")).toBeNull()
    expect(parseAtsListingUrl("https://example.com/jobs/1")).toBeNull()
  })

  test("humanizes board slugs", () => {
    expect(humanizeSlug("secure-code_labs")).toBe("Secure Code Labs")
  })
})

describe("fetchListing", () => {
  test("rejects invalid and private URLs before any request", async () => {
    const opts = options(() => html(""))
    expect(await fetchListing("not a url", opts)).toMatchObject({ ok: false, code: "invalid_url" })
    expect(await fetchListing("ftp://example.com/job", opts)).toMatchObject({ ok: false, code: "invalid_url" })
    const privateOpts = options(() => html(""), { resolveHost: async () => ["10.0.0.5"] })
    expect(await fetchListing("https://intranet.example.com/job", privateOpts)).toMatchObject({ ok: false, code: "unsafe_url" })
    expect(opts.requested).toEqual([])
    expect(privateOpts.requested).toEqual([])
  })

  test("reads Greenhouse postings from the board API", async () => {
    const opts = options((url) => {
      expect(url).toBe("https://boards-api.greenhouse.io/v1/boards/acme/jobs/42")
      return json({ title: "AppSec Engineer", company_name: "Acme", location: { name: "Vienna" }, content: LONG_JD.replace(/</g, "&lt;").replace(/>/g, "&gt;"), absolute_url: "https://job-boards.greenhouse.io/acme/jobs/42" })
    })
    const result = await fetchListing("https://job-boards.greenhouse.io/acme/jobs/42?utm_source=x", opts)
    expect(result).toMatchObject({ ok: true, method: "greenhouse_api", source: "greenhouse", title: "AppSec Engineer", company: "Acme", location: "Vienna", warnings: [] })
    if (result.ok) expect(result.description).toContain("- Own the secure SDLC")
  })

  test("falls back to the board name, then the slug, for the Greenhouse company", async () => {
    const opts = options((url) => url.endsWith("/jobs/42")
      ? json({ title: "AppSec Engineer", content: LONG_JD })
      : json({}, 500))
    const result = await fetchListing("https://job-boards.greenhouse.io/secure-labs/jobs/42", opts)
    expect(result).toMatchObject({ ok: true, company: "Secure Labs", warnings: ["The company name was guessed from the URL."] })
  })

  test("reports a removed ATS posting as not found without trying the page", async () => {
    const opts = options(() => json({ status: 404 }, 404))
    expect(await fetchListing("https://job-boards.greenhouse.io/acme/jobs/42", opts)).toMatchObject({ ok: false, code: "not_found" })
    expect(opts.requested).toHaveLength(1)
  })

  test("finds the Ashby posting in the board and reads the company from the page", async () => {
    const id = "64322bdb-0479-4eb0-b1c0-cc97558c517b"
    const opts = options((url) => url.startsWith("https://api.ashbyhq.com/")
      ? json({ jobs: [{ id: "other" }, { id, title: "Security Lead", location: "Berlin", isRemote: true, employmentType: "FullTime", descriptionHtml: LONG_JD, jobUrl: `https://jobs.ashbyhq.com/secfix/${id}`, isListed: true }] })
      : html("", '<meta property="og:site_name" content="Secfix">'))
    const result = await fetchListing(`https://jobs.ashbyhq.com/secfix/${id}`, opts)
    expect(result).toMatchObject({ ok: true, method: "ashby_api", title: "Security Lead", company: "Secfix", location: "Berlin (Remote)", employmentType: "FullTime", closed: false })
  })

  test("uses JobPosting JSON-LD from a career page", async () => {
    const posting = {
      "@context": "https://schema.org", "@type": "JobPosting", title: "Product Security Engineer",
      hiringOrganization: { "@type": "Organization", name: "Solid" }, description: LONG_JD,
      jobLocationType: "TELECOMMUTE", applicantLocationRequirements: [{ "@type": "Country", name: "Austria" }],
      employmentType: "FULL_TIME", validThrough: "2020-01-01",
    }
    const opts = options(() => html("<h1>Ignored</h1>", `<script type="application/ld+json">${JSON.stringify(posting)}</script>`))
    const result = await fetchListing("https://careers.example.com/jobs/7", opts)
    expect(result).toMatchObject({ ok: true, method: "json_ld", title: "Product Security Engineer", company: "Solid", location: "Remote · Austria", employmentType: "full time", closed: true })
    if (result.ok) expect(result.warnings).toContain("The listing looks closed or expired.")
  })

  test("follows redirects through the safe fetcher", async () => {
    const posting = { "@type": "JobPosting", title: "Engineer", hiringOrganization: { name: "Acme" }, description: LONG_JD }
    const opts = options((url) => url === "https://short.example.com/j"
      ? new Response(null, { status: 302, headers: { location: "https://careers.example.com/jobs/7" } })
      : html("", `<script type="application/ld+json">${JSON.stringify(posting)}</script>`))
    const result = await fetchListing("https://short.example.com/j", opts)
    expect(result).toMatchObject({ ok: true, finalUrl: "https://careers.example.com/jobs/7", company: "Acme" })
  })

  test("falls back to a job-board CLI before raw page text", async () => {
    const commands: string[][] = []
    const opts = options(() => html(`<main>${LONG_JD}</main>`), {
      runCommand: async (_command, args) => {
        commands.push(args)
        return { code: 0, stdout: JSON.stringify({ title: "AppSec Lead", company: "Affinity", location: "Lisbon", description: LONG_JD, isActive: true }), stderr: "", timedOut: false }
      },
    })
    const result = await fetchListing("https://pt.linkedin.com/jobs/view/appsec-lead-at-affinity-4500801320", opts)
    expect(result).toMatchObject({ ok: true, method: "source_detail", source: "linkedin-search", title: "AppSec Lead", company: "Affinity" })
    expect(commands[0]).toContain("detail")
    expect(commands[0].some((arg) => arg.endsWith("linkedin-search/cli/src/cli.ts"))).toBe(true)
  })

  test("uses the page's main text with a warning when nothing structured exists", async () => {
    const opts = options(() => html(`<nav>Home Jobs</nav><main><h1>Security Engineer</h1>${LONG_JD}</main>`, '<meta property="og:site_name" content="Acme">'))
    const result = await fetchListing("https://acme.example.com/careers/security-engineer", opts)
    expect(result).toMatchObject({ ok: true, method: "page_text", title: "Security Engineer", company: "Acme" })
    if (result.ok) {
      expect(result.description).not.toContain("Home Jobs")
      expect(result.warnings[0]).toContain("no structured job data")
    }
  })

  test("explains pages with no usable description", async () => {
    expect(await fetchListing("https://app.example.com/jobs/1", options(() => html('<div id="root"></div>'))))
      .toMatchObject({ ok: false, code: "no_listing" })
    expect(await fetchListing("https://app.example.com/jobs/1", options(() => html("", ""), {})).then((r) => r.ok)).toBe(false)
    expect(await fetchListing("https://app.example.com/jobs/1", options(() => new Response("denied", { status: 403 }))))
      .toMatchObject({ ok: false, code: "blocked" })
  })

  test("trims very long descriptions with a warning", async () => {
    const posting = { "@type": "JobPosting", title: "Engineer", hiringOrganization: { name: "Acme" }, description: `<p>${"word ".repeat(8000)}</p>` }
    const result = await fetchListing("https://careers.example.com/jobs/7", options(() => html("", `<script type="application/ld+json">${JSON.stringify(posting)}</script>`)))
    expect(result.ok).toBe(true)
    if (result.ok) {
      expect(result.description.length).toBeLessThanOrEqual(30_000)
      expect(result.warnings.join(" ")).toContain("cut to 30,000")
    }
  })
})
