import { describe, expect, test } from "bun:test"
import { classifyLocationEligibility, normalizeDiscoveredJob } from "../tools/generic_discovery"
import { toResult } from "../.agents/skills/arbeitnow-search/cli/src/helpers"

const marketing = "SoSafe has the ambition to become the leading human risk management provider in Europe. "
  + "Backed by leading VCs like Highland Europe and Global Founders Capital, we're rapidly expanding. "
  + "As one of the fastest-growing security awareness scale-ups worldwide, we empower people. "
const remoteEurope = { definition: {
  remote_only: true, work_models: ["remote"],
  allowed_regions: ["Austria", "EU", "EEA", "EMEA", "Europe", "worldwide"],
  eligibility_constraints: { remote_scope: "Austria/EU/EEA/EMEA/Europe/worldwide" },
} }
const europeOnly = { definition: { work_models: ["remote"], allowed_regions: ["Europe"] } }

function location(fields: Record<string, unknown>, profile: object) {
  const job = normalizeDiscoveredJob({ source: "test", title: "Application Security Engineer", company: "Example", ...fields }, "test")!
  return classifyLocationEligibility(job, profile as never)
}

describe("location: marketing words and city names", () => {
  test("the SoSafe Cologne listing is not accepted through marketing, but goes to review rather than being dropped", () => {
    expect(location({ location: "Cologne", description: marketing }, remoteEurope)).toBe("unclear")
  })

  test("marketing alone leaves an unlocated remote listing unclear", () => {
    expect(location({ location: null, remoteScope: "Remote", description: marketing }, remoteEurope)).toBe("unclear")
  })

  test.each([
    "This role is remote worldwide.",
    "You can work from anywhere.",
    "We hire candidates from anywhere in the world.",
  ])("a work-from-anywhere sentence still counts: %s", (sentence) => {
    expect(location({ location: null, remoteScope: "Remote", description: `${sentence} ${marketing}` }, remoteEurope)).toBe("eligible")
  })

  test("a known city inside an allowed region is eligible", () => {
    expect(location({ location: "Cologne", remoteScope: "Remote", description: "Build things." }, europeOnly)).toBe("eligible")
    expect(location({ location: "Kraków", remoteScope: "Remote", description: "Build things." }, europeOnly)).toBe("eligible")
  })

  test("a US state after a city wins over the European city", () => {
    expect(location({ location: "Dublin, CA", remoteScope: "Remote", description: "Build things." }, europeOnly)).toBe("ineligible")
  })
})

describe("Arbeitnow remote flag", () => {
  const base = { slug: "role-1", title: "Security Engineer", company_name: "Example", location: "Cologne", url: "https://example.test/1" }
  test("remote: true becomes a Remote work-model scope", () => {
    expect(toResult({ ...base, remote: true } as never)?.remoteScope).toBe("Remote")
  })
  test("remote: false stays unknown rather than on-site", () => {
    expect(toResult({ ...base, remote: false } as never)?.remoteScope).toBeNull()
  })
})

describe("location: European listings that allow remote work from the EU", () => {
  const filler = " Build security tooling with the platform team and review designs.".repeat(3)
  test.each([
    ["Berlin, Germany", "Remote", "You can work remotely from anywhere in the EU."],
    ["Munich, Germany", null, "This position is open to candidates across the European Union, fully remote."],
    ["Barcelona, Spain", "Remote", "EU residents welcome."],
    ["Warsaw, Poland", "Remote", "We hire across Europe."],
  ])("an EU-wide statement outranks a single European office: %s", (loc, remoteScope, sentence) => {
    expect(location({ location: loc, remoteScope, description: sentence + filler }, remoteEurope)).toBe("eligible")
  })

  test.each([["Paris", "Remote"], ["Germany", "Remote"], ["Tallinn", "Remote"]])("a single European country without a statement needs review: %s", (loc, remoteScope) => {
    expect(location({ location: loc, remoteScope, description: "Join our team." + filler }, remoteEurope)).toBe("unclear")
  })

  test.each([
    ["Remote Germany", null, ""],
    ["Germany only", "Remote", ""],
    ["Germany, Spain, United Kingdom", "Remote", ""],
    ["Berlin, Germany", "Remote", "We are expanding across Europe with offices in Berlin."],
  ])("explicit restrictions and company marketing are not EU-wide: %s", (loc, remoteScope, sentence) => {
    expect(location({ location: loc, remoteScope, description: sentence + filler }, remoteEurope)).not.toBe("eligible")
  })

  test("company staff located across EMEA is not an EU-wide remote statement (Devoteam)", () => {
    const description = "With our 800+ experts located across EMEA, we secure large companies." + filler
    expect(location({ location: "Lisboa, Lisbon, Portugal", remoteScope: "Remote", description }, remoteEurope)).toBe("unclear")
  })
})
