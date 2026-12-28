import { describe, expect, test } from "bun:test"
import { buildSearchQueries } from "../tools/generic_discovery"
import { feedJobMatchesQuery, makeCliSourceRunnerWithCommand, profileLocationScopes, providerLocationScopes } from "../tools/job_pipeline"
import type { NormalizedJob } from "../tools/job_availability_validator"

const weekday = new Date("2026-10-13T12:00:00.000Z")
const regions = ["Austria", "EU", "EEA", "EMEA", "Europe", "worldwide"]
const ok = (results: unknown[]) => ({ code: 0, stdout: JSON.stringify({ results }), stderr: "", timedOut: false })
const listing = (id: string, title: string, extra: Record<string, unknown> = {}) => ({ id, title, company: `${id} Co`, url: `https://example.test/${id}`, tags: [], ...extra })

describe("feed portals", () => {
  test("fetch the feed once and apply every query locally", async () => {
    const calls: string[][] = []
    const runner = makeCliSourceRunnerWithCommand("weworkremotely-search", (query, limit) => ["search", "--query", query, "--limit", String(limit), "--format", "json"])
    const result = await runner({
      discoveryQueries: ["Security Engineer", "AppSec", "Security Lead"],
      now: weekday,
      commandRunner: async (_command, args) => {
        calls.push(args)
        return ok([
          listing("a", "Senior Security Engineer"),
          listing("b", "Product Designer", { description: "AppSec reviews with the Security Lead" }),
          listing("c", "Backend Engineer"),
        ])
      },
    })
    expect(calls).toHaveLength(1)
    expect(calls[0]).not.toContain("--query")
    expect(calls[0][calls[0].indexOf("--limit") + 1]).toBe("1000")
    expect(result.jobs.map((job) => job.id).sort()).toEqual(["a", "b"])
    const b = result.jobs.find((job) => job.id === "b")!
    expect((b.metadata as Record<string, unknown>).acquisitionQueries).toEqual(["AppSec", "Security Lead"])
    expect(result.detail).toMatchObject({ status: "success", queriesAttempted: 3, pagesAttempted: 1 })
  })

  test("match only the fields the portal's own CLI searches", () => {
    const job = listing("a", "Platform Engineer", { description: "security engineer on call" })
    expect(feedJobMatchesQuery(job, "Security Engineer", ["title", "company", "location", "tags"])).toBe(false)
    expect(feedJobMatchesQuery(job, "Security Engineer", ["title", "description"])).toBe(true)
    expect(feedJobMatchesQuery(job, "  ", ["title", "description"])).toBe(false)
  })

  test("page through a paged feed until a page is empty", async () => {
    const pages: string[] = []
    const runner = makeCliSourceRunnerWithCommand("arbeitnow-search", (query, limit) => ["search", "--query", query, "--limit", String(limit), "--format", "json"])
    const result = await runner({
      discoveryQueries: ["Security Engineer"],
      now: weekday,
      commandRunner: async (_command, args) => {
        const page = args[args.indexOf("--page") + 1]
        pages.push(page)
        return ok(page === "1" ? [listing("p1", "Security Engineer")] : [])
      },
    })
    expect(pages).toEqual(["1", "2"])
    expect(result.jobs).toHaveLength(1)
  })
})

describe("request pacing and rate limits", () => {
  test("space out queries to portals that block bursts", async () => {
    const waits: number[] = []
    const runner = makeCliSourceRunnerWithCommand("jobgether-search", (query) => ["search", "--query", query, "--format", "json"])
    await runner({
      discoveryQueries: ["Security Engineer", "Security Lead", "AppSec"],
      now: weekday,
      sleep: async (ms) => { waits.push(ms) },
      commandRunner: async () => ok([]),
    })
    expect(waits).toEqual([2_500, 2_500])
  })

  test("do not pace portals without a burst limit", async () => {
    const waits: number[] = []
    const runner = makeCliSourceRunnerWithCommand("jobicy-search", (query) => ["search", "--query", query, "--format", "json"])
    await runner({ discoveryQueries: ["Security Engineer", "Security Lead"], now: weekday, sleep: async (ms) => { waits.push(ms) }, commandRunner: async () => ok([]) })
    expect(waits).toEqual([])
  })

  test("wait once and retry the same request after a 429", async () => {
    const waits: number[] = []
    const queries: string[] = []
    let attempts = 0
    const runner = makeCliSourceRunnerWithCommand("himalayas-search", (query) => ["search", "--query", query, "--format", "json"])
    const result = await runner({
      discoveryQueries: ["Security Engineer", "Security Lead"],
      now: weekday,
      sleep: async (ms) => { waits.push(ms) },
      commandRunner: async (_command, args) => {
        attempts++
        queries.push(args[args.indexOf("--query") + 1])
        if (attempts === 2) return { code: 1, stdout: "", stderr: "Unable to fetch Himalayas jobs: 429 Too Many Requests", timedOut: false }
        return ok([listing(`h${attempts}`, "Security Engineer")])
      },
    })
    expect(queries).toEqual(["Security Engineer", "Security Lead", "Security Lead"])
    expect(waits).toEqual([2_500, 30_000, 2_500])
    expect(result.detail.status).toBe("success")
    expect(result.jobs).toHaveLength(2)
  })

  test("do not retry an authorization failure", async () => {
    const waits: number[] = []
    let attempts = 0
    const runner = makeCliSourceRunnerWithCommand("jobgether-search", (query) => ["search", "--query", query])
    const result = await runner({
      discoveryQueries: ["Security Engineer"],
      sleep: async (ms) => { waits.push(ms) },
      commandRunner: async () => { attempts++; return { code: 1, stdout: "", stderr: "401 Unauthorized", timedOut: false } },
    })
    expect(attempts).toBe(1)
    expect(waits).toEqual([])
    expect(result.detail.status).toBe("authorization_failed")
  })
})

describe("remote evidence from remote-only boards", () => {
  const run = async (source: string, results: unknown[]) => {
    const runner = makeCliSourceRunnerWithCommand(source, (query) => ["search", "--query", query, "--format", "json"])
    return (await runner({ discoveryQueries: ["Security Engineer"], now: weekday, sleep: async () => {}, commandRunner: async () => ok(results) })).jobs
  }

  test("a remote-only board marks listings without a work model as remote", async () => {
    const [job] = await run("himalayas-search", [listing("h", "Security Engineer", { location: "Austria, Germany" })])
    expect(job.remoteScope).toBe("Remote")
    expect((job.metadata as Record<string, unknown>).remoteEvidence).toBe("remote_only_board")
  })

  test("the board never overrides a work model the listing states", async () => {
    const [job] = await run("jobicy-search", [listing("j", "Security Engineer", { remoteScope: "Remote - EMEA" })])
    expect(job.remoteScope).toBe("Remote - EMEA")
    expect((job.metadata as Record<string, unknown>).remoteEvidence).toBeUndefined()
  })

  test("LinkedIn's remote filter is not treated as evidence", async () => {
    const [job] = await run("linkedin-search", [listing("l", "Security Engineer", { location: "Vienna, Austria" })])
    expect(job.remoteScope).toBeUndefined()
  })
})

describe("provider location scopes", () => {
  test("read the profile's home country and region", () => {
    expect(profileLocationScopes(regions)).toEqual({ country: "Austria", region: "Europe" })
    expect(profileLocationScopes(["Europe", "worldwide"])).toEqual({ region: "Europe" })
    expect(profileLocationScopes(["Austria", "Germany", "EU"])).toEqual({ region: "Europe" })
    expect(profileLocationScopes([])).toEqual({})
  })

  test("LinkedIn searches the home country, and Europe for precise titles only", () => {
    expect(providerLocationScopes("linkedin-search", regions, false)).toEqual(["Austria"])
    expect(providerLocationScopes("linkedin-search", regions, true)).toEqual(["Austria", "Europe"])
    expect(providerLocationScopes("linkedin-search", ["Europe", "worldwide"], true)).toEqual(["Europe"])
    expect(providerLocationScopes("linkedin-search", [], true)).toEqual(["Remote"])
  })

  test("Himalayas uses a country it knows; Jobgether gets no filter", () => {
    expect(providerLocationScopes("himalayas-search", regions, false)).toEqual(["Austria"])
    expect(providerLocationScopes("himalayas-search", ["Atlantis", "Europe"], false)).toEqual([undefined])
    expect(providerLocationScopes("jobgether-search", regions, false)).toEqual([undefined])
  })

  test("other sources keep the single-location rule", () => {
    expect(providerLocationScopes("jobicy-search", regions, true)).toEqual([undefined])
    expect(providerLocationScopes("jobicy-search", ["Europe"], true)).toEqual(["Europe"])
    expect(providerLocationScopes("jobicy-search", ["worldwide"], true)).toEqual([undefined])
  })
})

describe("query list", () => {
  const profile = (definition: Record<string, unknown>) => ({ id: 1, user_id: "u", name: "p", is_active: true, min_fit_score: 60, definition })

  test("swap Security and Cybersecurity only in two-word titles", () => {
    const queries = buildSearchQueries(profile({ target_titles: ["Security Engineer", "Application Security Engineer", "Cybersecurity Consultant"] }), "broad")
    expect(queries).toContain("Cybersecurity Engineer")
    expect(queries).toContain("Security Consultant")
    expect(queries).not.toContain("Application Cybersecurity Engineer")
    expect(queries).toContain("Cybersecurity")
  })

  test("keep the Cybersecurity catch-all for any security profile, and none for others", () => {
    expect(buildSearchQueries(profile({ target_titles: ["Application Security Engineer"] }), "broad")).toEqual(["Application Security Engineer", "Cybersecurity"])
    expect(buildSearchQueries(profile({ target_titles: ["Accountant"] }), "broad")).toEqual(["Accountant"])
  })
})

describe("LinkedIn home-country scope keeps only remote postings", () => {
  const profile = { id: 1, user_id: "u", name: "p", is_active: true, min_fit_score: 60, definition: { target_titles: ["Security Engineer"], work_models: ["remote"], allowed_regions: regions } }
  const postings: Record<string, string | undefined> = {
    remote: "We are hiring a security engineer. This is a fully remote role; work remotely from anywhere in Austria.",
    hybrid: "Security engineer for our Vienna team. This is a hybrid role with three days in the office.",
    onsite: "Security engineer. This is an on-site role in Linz.",
    silent: "Join our security team in Vienna and protect our platform.",
    unfetched: undefined,
  }
  const austria = Object.keys(postings).map((id) => listing(id, "Security Engineer", { location: "Vienna, Austria" }))
  const runLinkedIn = async (commandRunner: (command: string, args: string[]) => Promise<{ code: number | null; stdout: string; stderr: string; timedOut: boolean }>, queries = ["Security Engineer"]) => {
    const fetched: string[] = []
    const runner = makeCliSourceRunnerWithCommand("linkedin-search", (query) => ["search", "--query", query, "--format", "json"])
    const result = await runner({
      discoveryQueries: queries,
      discoveryPriorityQueries: queries,
      discoveryLocations: regions,
      searchProfile: profile,
      now: weekday,
      sleep: async () => {},
      commandRunner,
      detailFetcher: async (jobs: NormalizedJob[]) => {
        fetched.push(...jobs.map((job) => String(job.id)))
        return { jobs: jobs.map((job) => ({ ...job, description: postings[String(job.id)] })) }
      },
    })
    return { result, fetched }
  }
  const byScope = (austriaJobs: unknown[], europeJobs: unknown[]) => async (_command: string, args: string[]) =>
    ok(args[args.indexOf("--location") + 1] === "Austria" ? austriaJobs : europeJobs)

  test("keep remote postings, drop hybrid, on-site, silent and unfetched ones", async () => {
    const sales = listing("sales", "Sales Manager", { location: "Vienna, Austria" })
    const { result, fetched } = await runLinkedIn(byScope([...austria, sales], [listing("eu", "Security Engineer", { location: "Lisbon, Portugal" })]))
    expect(result.jobs.map((job) => job.id).sort()).toEqual(["eu", "remote"])
    expect(fetched).not.toContain("sales")
    const remote = result.jobs.find((job) => job.id === "remote")!
    expect((remote.metadata as Record<string, unknown>).remoteEvidence).toBe("posting_text")
    expect(remote.description).toContain("fully remote")
    expect(result.detail.remoteCheck).toEqual({ candidates: 6, unrelatedRole: 1, checked: 4, remote: 1, hybrid: 1, onsite: 1, noRemoteStatement: 1, postingUnavailable: 1 })
  })

  test("a listing also found through the European scope is kept without a check", async () => {
    const shared = listing("shared", "Security Engineer", { location: "Vienna, Austria" })
    const { result, fetched } = await runLinkedIn(byScope([shared], [shared]))
    expect(result.jobs.map((job) => job.id)).toEqual(["shared"])
    expect(fetched).toEqual([])
    expect(result.detail.remoteCheck?.candidates).toBe(0)
  })

  test("the check still applies when LinkedIn stops answering mid-run", async () => {
    let calls = 0
    const { result } = await runLinkedIn(async () => {
      calls++
      return calls === 1 ? ok(austria) : { code: 1, stdout: "", stderr: "401 Unauthorized", timedOut: false }
    })
    expect(result.detail.status).toBe("authorization_failed")
    expect(result.jobs.map((job) => job.id)).toEqual(["remote"])
  })

  test("no home country means no check", async () => {
    const runner = makeCliSourceRunnerWithCommand("linkedin-search", (query) => ["search", "--query", query, "--format", "json"])
    const result = await runner({ discoveryQueries: ["Security Engineer"], discoveryLocations: ["Europe"], searchProfile: profile, now: weekday, sleep: async () => {}, commandRunner: async () => ok(austria) })
    expect(result.jobs).toHaveLength(austria.length)
    expect(result.detail.remoteCheck).toBeUndefined()
  })
})
