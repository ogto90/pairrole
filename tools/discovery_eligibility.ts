/** SearchProfile eligibility: role, location, language, employment type and seniority. */
import { postingLanguage } from "./posting_language"
import { jobMetadataIssues } from "./job_metadata"
import { classifyWorkModel, mentionsRemoteWork } from "./work_model"
import { type AssociationOutcome, type DiscoveredJob, type SearchProfileDefinition, type SearchProfileRecord } from "./discovery_types"
import { normalized, text, unique, values } from "./discovery_normalize"
import cityCountryData from "../matching/data/city_countries.json"

function excludedTitleTerms(profile: SearchProfileRecord): string[] {
  const definition = profile.definition ?? {}
  return unique([...values(definition, "excluded_title_patterns", "excludedTitles"), ...values(definition, "excluded_titles", "excluded_titles")]).map(normalized)
}

function excludedConceptTerms(profile: SearchProfileRecord): string[] {
  const definition = profile.definition ?? {}
  return unique([...values(definition, "excluded_terms", "excluded_terms"), ...values(definition, "excluded_concepts", "excludedConcepts")]).map(normalized)
}

function normalizeWords(value: string): string {
  return normalized(value).replace(/[^\p{L}\p{N}]+/gu, " ").replace(/\bcybersecurity\b/g, "security").trim()
}

/** Normalize the haystack once when testing it against many terms. */
function wholeTermMatcher(haystack: string): (term: string) => boolean {
  const body = ` ${normalizeWords(haystack)} `
  return (term) => {
    const needle = ` ${normalizeWords(term)} `
    return needle.trim().length > 0 && body.includes(needle)
  }
}

export type RoleEligibility = "target_match" | "target_adjacent" | "unrelated" | "excluded" | "unclear"

function matchingTerms(profile: SearchProfileRecord, keys: Array<[keyof SearchProfileDefinition, keyof SearchProfileDefinition]>): string[] {
  return unique(keys.flatMap(([snake, camel]) => values(profile.definition ?? {}, snake, camel)))
}

function targetTerms(profile: SearchProfileRecord): string[] {
  return matchingTerms(profile, [["target_titles", "targetTitles"], ["target_terms", "target_terms"], ["role_families", "roleFamilies"], ["positive_concepts", "positiveConcepts"]])
}

export function classifyTargetRole(title: string, profile: SearchProfileRecord): RoleEligibility {
  const inTitle = wholeTermMatcher(title)
  if (excludedTitleTerms(profile).some(inTitle) || excludedConceptTerms(profile).some(inTitle)) return "excluded"
  const adjacent = matchingTerms(profile, [["target_adjacent_terms", "target_adjacent_terms"]])
  if (adjacent.some(inTitle)) return "target_adjacent"
  const targets = targetTerms(profile)
  if (!targets.length) return "unclear"
  if (targets.some(inTitle)) return "target_match"
  return "unrelated"
}

export function classifyTargetRoleAfterDescription(title: string, description: string | null, profile: SearchProfileRecord): RoleEligibility {
  const preliminary = classifyTargetRole(title, profile)
  if (preliminary !== "target_adjacent") return preliminary
  const plain = (description ?? "").replace(/<[^>]*>/g, " ").replace(/\s+/g, " ")
  if (!plain) return "unclear"
  const inDescription = wholeTermMatcher(plain)
  if (excludedConceptTerms(profile).some(inDescription)) return "excluded"
  return targetTerms(profile).some(inDescription) ? "target_match" : "unrelated"
}

export type LocationEligibility = "eligible" | "ineligible" | "unclear"

export interface FinalJobEligibility {
  role: RoleEligibility
  location: LocationEligibility
  language: "eligible" | "ineligible" | "unclear"
  employmentType: "eligible" | "ineligible" | "unclear"
  seniority: "eligible" | "ineligible" | "unclear"
  metadata_unresolved: boolean
  metadata_issues: string[]
  actionable: boolean
}

function eligibleRegions(profile: SearchProfileRecord): string[] {
  const definition = profile.definition ?? {}
  const constraints = definition.eligibility_constraints
  const requested = constraints && typeof constraints === "object" ? String((constraints as Record<string, unknown>).remote_scope ?? "") : ""
  return unique([...values(definition, "allowed_regions", "allowed_regions"), ...values(definition, "allowed_countries", "allowed_countries"), ...values(definition, "locations", "locations"), ...requested.split(/[\/,]+/)]).filter(Boolean)
}

const LOCATION_REGIONS: Record<string, RegExp> = {
  europe: /\b(?:europe|european union|eu|eea|emea)\b/i,
  "north america": /\b(?:north america|united states|u\.s\.|usa|us|canada)\b/i,
  "latin america": /\b(?:latin america|latam|brazil|mexico|argentina)\b/i,
  apac: /\b(?:apac|asia pacific|india|singapore|china|japan|australia|new zealand|philippines|malaysia|vietnam|taiwan)\b/i,
}

const EUROPEAN_COUNTRY_CODES = new Set("AL AD AT BA BE BG BY CH CY CZ DE DK EE ES FI FR GB GR HR HU IE IS IT LI LT LU LV MC MD ME MK MT NL NO PL PT RO RS RU SE SI SK SM TR UA VA XK".split(" "))
const NORTH_AMERICAN_COUNTRY_CODES = new Set(["US", "CA"])
const LATIN_AMERICAN_COUNTRY_CODES = new Set("AR BO BR CL CO CR CU DO EC GT HN HT JM MX NI PA PE PR PY SV UY VE".split(" "))

const EMPLOYMENT_COUNTRIES: Record<string, string[]> = {
  Austria: ["Austria", "AT", "Vienna"], Germany: ["Germany", "DE"], Poland: ["Poland", "PL"],
  "United States": ["United States", "US", "USA", "U.S.", "U.S.A.", "San Francisco Bay Area", "San Francisco"], "United Kingdom": ["United Kingdom", "UK", "GB", "Britain", "London"],
  France: ["France", "FR"], Portugal: ["Portugal", "PT", "Lisbon"], Spain: ["Spain", "ES"], Italy: ["Italy", "IT"],
  Ireland: ["Ireland", "IE"], Netherlands: ["Netherlands", "NL"], Belgium: ["Belgium", "BE"], Denmark: ["Denmark", "DK"],
  Sweden: ["Sweden", "SE"], Norway: ["Norway", "NO"], Finland: ["Finland", "FI"], Switzerland: ["Switzerland", "CH"],
  Czechia: ["Czechia", "Czech Republic", "CZ"], Romania: ["Romania", "RO"], Bulgaria: ["Bulgaria", "BG"],
  Croatia: ["Croatia", "HR"], Greece: ["Greece", "GR"], Hungary: ["Hungary", "HU"], Lithuania: ["Lithuania", "LT"],
  Latvia: ["Latvia", "LV"], Estonia: ["Estonia", "EE"], Slovakia: ["Slovakia", "SK"], Slovenia: ["Slovenia", "SI"],
  Cyprus: ["Cyprus", "CY"], Malta: ["Malta", "MT"], Iceland: ["Iceland", "IS"], Liechtenstein: ["Liechtenstein", "LI"],
  Canada: ["Canada", "CA"], India: ["India", "IN"], Australia: ["Australia", "AU"], Japan: ["Japan", "JP"],
  Singapore: ["Singapore", "SG"], Brazil: ["Brazil", "BR"], Mexico: ["Mexico", "MX"],
  Malaysia: ["Malaysia", "MY"], "New Zealand": ["New Zealand", "NZ"], Argentina: ["Argentina", "AR"],
  "South Africa": ["South Africa", "ZA"], "United Arab Emirates": ["United Arab Emirates", "UAE", "AE"],
  Israel: ["Israel", "IL"], "Saudi Arabia": ["Saudi Arabia", "KSA", "SA"], Luxembourg: ["Luxembourg", "LU"],
}

// Matchers are built once. A two-letter code must stand alone (case-sensitive
// except US/UK/GB); longer aliases are whole-word matches on normalized text.
const EMPLOYMENT_COUNTRY_MATCHERS: Array<[string, Array<RegExp | string>]> = Object.entries(EMPLOYMENT_COUNTRIES).map(([country, aliases]) => [
  country,
  aliases.map((alias) => alias.length === 2
    ? new RegExp(`(?<![\\p{L}])${alias}(?![\\p{L}])`, /^(US|UK|GB)$/i.test(alias) ? "iu" : "u")
    : ` ${normalizeWords(alias)} `),
])

const US_STATE_CODES = "AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC"

// Cities shared with matching/job_eligibility.py. A city names its country
// unless a US state follows it ("Dublin, CA").
const CITY_MATCHERS: Array<[string, RegExp]> = Object.entries(cityCountryData as Record<string, string | string[]>)
  .filter((entry): entry is [string, string[]] => !entry[0].startsWith("_") && Array.isArray(entry[1]))
  .map(([country, cities]) => [country, new RegExp(
    `(?<![\\p{L}\\p{N}])(?:${cities.map((city) => city.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})(?![\\p{L}\\p{N}])(?!\\s*,\\s*(?:${US_STATE_CODES})\\b)`,
    "iu",
  )])
for (const [country, matcher] of CITY_MATCHERS) {
  EMPLOYMENT_COUNTRY_MATCHERS.find(([name]) => name === country)?.[1].push(matcher)
}

function cityCountries(text: string): string[] {
  return CITY_MATCHERS.filter(([, matcher]) => matcher.test(text)).map(([country]) => country)
}

// "Worldwide", "global" and "anywhere" are often company marketing ("offices
// worldwide", "Global Founders Capital"). In a description they only describe
// where the job can be done inside a work-location phrase.
// Keep in sync with _WORK_ANYWHERE in matching/job_eligibility.py.
const WORK_ANYWHERE = /\b(?:work(?:ing)?\s+(?:remotely\s+)?from\s+anywhere|anywhere\s+in\s+the\s+world|(?:remote(?:ly)?|hir(?:e|ing)|recruit(?:ing)?|candidates?|applicants?|location|based)\W{1,3}(?:\w+\W+){0,2}?(?:worldwide|globally|anywhere)\b|(?:worldwide|global(?:ly)?)\W{1,3}remote\b)/i

// A statement that the role is open across Europe ("remote work within the
// EU", "hire anywhere in Europe", "EU-based", "Location(s): UK, Europe"). It
// outranks a single office country or city in the location fields.
// Keep in sync with _EU_WIDE_WORK in matching/job_eligibility.py.
const EU_WIDE_WORK = /\b(?:remote(?:ly)?|work(?:ing)?\s+from\s+home|home[- ]?office|candidates?|applicants?|residents?|hir(?:e|ing)|located|based|locations?)\b(?:\(s\))?[^.!?\n]{0,60}?\b(?:EU|EEA|EMEA|Europe|European\s+Union|European\s+countries)\b|\b(?:EU|EEA|EMEA|Europe|European)[- ](?:based|wide|remote|residents?|candidates?|applicants?)\b(?!\s+(?:advisors?|partners?|customers?|clients?|teams?|compan\w+|offices?|investors?|entit\w+|subsidiar\w+|banks?|regulators?|users?|businesses|organi[sz]ations?|startups?|scale-?ups?))/gi
const NOT_A_WORK_SCOPE = /\b(?:expand\w*|grow\w*|offices?|customers?|clients?|leading|provider|market\w*|presence|footprint|only|except|excluding|not)\b/i

// "800+ experts located across EMEA" describes the company's staff, not where
// this role can be done. Keep in sync with _COMPANY_STAFF_BEFORE in matching/job_eligibility.py.
const COMPANY_STAFF_BEFORE = /\b(?:experts?|employees|people|staff|colleagues|consultants|engineers|professionals|members|teams?|offices?|hubs?)\s+(?:are\s+)?$/i

function euWideWorkStatement(description: string, allowed: string[]): boolean {
  return [...description.matchAll(EU_WIDE_WORK)].some((match) => {
    const phrase = match[0]
    const start = match.index ?? 0
    if (/^(?:located|based)\b/i.test(phrase) && COMPANY_STAFF_BEFORE.test(description.slice(Math.max(0, start - 40), start))) return false
    return !NOT_A_WORK_SCOPE.test(phrase) && geographyMatches(phrase.replace(/\bEuropean\b(?!\s+Union)/gi, "Europe"), allowed)
  })
}

function isEuropeanCountry(country: string): boolean {
  return EMPLOYMENT_COUNTRIES[country]?.some((alias) => EUROPEAN_COUNTRY_CODES.has(alias)) ?? false
}

/** Whether the profile's allowed places include this country, directly or as part of Europe. */
function countryAllowed(country: string, allowed: string[]): boolean {
  const permitted = allowed.join(" ")
  return employmentCountries(permitted).includes(country)
    || (isEuropeanCountry(country) && /(?:europe|\beu\b|\beea\b|emea)/i.test(permitted))
}

// Normalized alias -> countries, in EMPLOYMENT_COUNTRIES order.
const EMPLOYMENT_COUNTRIES_BY_ALIAS = new Map<string, string[]>()
for (const [country, aliases] of Object.entries(EMPLOYMENT_COUNTRIES)) {
  for (const alias of new Set(aliases.map(normalized))) {
    EMPLOYMENT_COUNTRIES_BY_ALIAS.set(alias, [...(EMPLOYMENT_COUNTRIES_BY_ALIAS.get(alias) ?? []), country])
  }
}

function employmentCountries(text: string): string[] {
  const body = ` ${normalizeWords(text)} `
  return EMPLOYMENT_COUNTRY_MATCHERS.filter(([, matchers]) => matchers.some((matcher) =>
    typeof matcher === "string" ? matcher.trim().length > 0 && body.includes(matcher) : matcher.test(text)
  )).map(([country]) => country)
}

function countryScopeCompatibility(text: string, allowed: string[]): boolean | null | undefined {
  const countries = employmentCountries(text)
  const broad = /\b(?:europe|european union|eu|eea|emea|worldwide|global|anywhere)\b/i.test(text)
  if (!countries.length || (broad && !/\bonly\b|\brestricted\b|\blimited\b/i.test(text))) return undefined
  const anchors = allowed.flatMap((value) => EMPLOYMENT_COUNTRIES_BY_ALIAS.get(normalized(value)) ?? [])
  if (anchors.length) return countries.some((country) => anchors.includes(country))
  if (allowed.some((value) => geographyMatches(text, [value]))) return true
  return allowed.every((value) => /^(?:worldwide|global|anywhere)$/i.test(value)) ? null : false
}

const EMPLOYER_SCOPE = /(?:remote(?:ly)?\s+(?:(?:within|in|from|across)\b|(?:position|role|job)\s+(?:is\s+)?based\s+in)|(?:must|need\s+to|required\s+to)\s+(?:(?:be|reside|live|work)\s+)*(?:based|located|reside|live|work)?\s*(?:in|within)\b|(?:candidates|applicants|you)\s+(?:(?:must|need\s+to|are\s+required\s+to|can|may)\s+)?(?:be\s+)?(?:based|located|residing|resident)\s+(?:in|within)\b|(?:if\s+you\s+are\s+based\s+in)\b|(?:possibility\s+to\s+work\s+remotely\s*\(?if\s+you\s+are\s+based\s+in)\b|(?:only|exclusively)\s+(?:for\s+)?(?:candidates\s+)?(?:based|located|residing)\s+in\b)[^.!?\n]{0,160}/gi
const EMPLOYER_COUNTRY_ONLY = new RegExp(`\\b(?:${Object.keys(EMPLOYMENT_COUNTRIES).map((country) => country.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})[- ]only\\b[^.!?\\n]{0,160}`, "gi")

function employerGeography(description: string, title: string, allowed: string[]): LocationEligibility | undefined {
  const phrases = [...description.matchAll(EMPLOYER_SCOPE), ...description.matchAll(EMPLOYER_COUNTRY_ONLY)].map((match) => match[0])
  if (/\b(?:excluding|except|not\s+available\s+in)\s+Austria\b/i.test(description)
    && allowed.some((value) => /^(?:austria|at|vienna)$/i.test(value))) return "ineligible"
  // The title is a fallback when the JD does not state an employer scope.
  if (!phrases.length) phrases.push(...[...title.matchAll(EMPLOYER_SCOPE)].map((match) => match[0]))
  const known = phrases.flatMap((phrase) => {
    if (!employmentCountries(phrase).length && !/\b(?:europe|european union|eu|eea|emea|worldwide|global|anywhere)\b/i.test(phrase)) return []
    const country = countryScopeCompatibility(phrase, allowed)
    return [country === undefined ? geographyMatches(phrase, allowed) : country]
  })
  if (known.includes(null) || (known.includes(true) && known.includes(false))) return "unclear"
  if (known.includes(false)) return "ineligible"
  if (known.includes(true)) return "eligible"
  return phrases.some((phrase) => /^(?:must|need|required|candidates|applicants|if|only|exclusively|remote(?:ly)?\s+(?:within|in))\b/i.test(phrase)) ? "unclear" : undefined
}

function locationCountryCodes(value: string | null | undefined): string[] {
  if (!value) return []
  const tokens = value.split(",").map((token) => token.trim().toUpperCase())
  return tokens.length >= 3 && tokens.every((token) => /^[A-Z]{2}$/.test(token)) ? tokens : []
}

function geographyMatches(text: string, allowed: string[], countryCodes: string[] = []): boolean {
  const permitted = allowed.join(" ")
  const named = employmentCountries(text)
  const requested = employmentCountries(permitted)
  if (named.some((country) => requested.includes(country))) return true
  if (/(?:europe|\beu\b|\beea\b|emea)/i.test(permitted)
    && cityCountries(text).some((country) => EMPLOYMENT_COUNTRIES[country]?.some((alias) => EUROPEAN_COUNTRY_CODES.has(alias)))) return true
  if (/\b(?:europe|european union|eu|eea|emea)\b/i.test(text)
    && requested.some((country) => EMPLOYMENT_COUNTRIES[country]?.some((alias) => EUROPEAN_COUNTRY_CODES.has(alias)))) return true
  if (/(?:europe|\beu\b|\beea\b|emea)/i.test(text) && /(?:europe|\beu\b|\beea\b|emea)/i.test(permitted)) return true
  if (/(?:europe|\beu\b|\beea\b|emea)/i.test(permitted) && countryCodes.some((code) => EUROPEAN_COUNTRY_CODES.has(code))) return true
  if (/north america/i.test(permitted) && countryCodes.some((code) => NORTH_AMERICAN_COUNTRY_CODES.has(code))) return true
  if (/(?:latin america|\blatam\b)/i.test(permitted) && countryCodes.some((code) => LATIN_AMERICAN_COUNTRY_CODES.has(code))) return true
  for (const [region, pattern] of Object.entries(LOCATION_REGIONS)) {
    if (pattern.test(text) && pattern.test(permitted)) return true
    if (region === "europe" && /\b(?:austria|germany|france|poland|ireland|netherlands|spain|italy|portugal|sweden|finland|denmark|belgium|switzerland|norway|uk|united kingdom)\b/i.test(text)
      && /(?:europe|\beu\b|\beea\b|emea)/i.test(permitted)) return true
  }
  return false
}

export function classifyLocationEligibility(job: DiscoveredJob, profile: SearchProfileRecord): LocationEligibility {
  const definition = profile.definition ?? {}
  const workModels = values(definition, "work_models", "workModels").map((value) => normalized(value).replace(/[- ]/g, ""))
  if (definition.remote_only === true && !workModels.includes("remote")) workModels.push("remote")
  const scope = (job.remoteScope ?? "").toLowerCase()
  const location = (job.location ?? "").toLowerCase()
  const description = (job.description ?? "").replace(/<[^>]*>/g, " ")
  const workModel = classifyWorkModel({
    title: job.title, location: job.location, remoteScope: job.remoteScope, description,
    structuredWorkModel: job.raw.sourceType === "ats" ? text(job.raw.workplaceType) : null,
  })
  const workUnclear = workModels.length > 0 && workModel === "unknown"
  if (workModels.length && workModel !== "unknown" && !workModels.includes(workModel)) return "ineligible"
  // A remote-only profile needs some sign of remote work. Only judge a full
  // description: shorter ones still go on to evidence hydration, which fetches it.
  // Keep in sync with _work_model_status in matching/job_eligibility.py.
  if (workUnclear && workModels.includes("remote") && !workModels.includes("hybrid") && !workModels.includes("onsite")
    && job.descriptionKind === "full"
    && !mentionsRemoteWork({ title: job.title, location: job.location, remoteScope: job.remoteScope, description })) return "ineligible"
  const allowed = eligibleRegions(profile)
  const excluded = unique([
    ...values(definition, "excluded_regions", "excluded_regions"),
    ...values(definition, "excluded_countries", "excluded_countries"),
  ])
  const countryCodes = locationCountryCodes(job.location)
  if (/\b(?:excluding|except|not\s+available\s+in)\s+Austria\b/i.test(`${job.remoteScope ?? ""} ${job.location ?? ""} ${description}`)
    && allowed.some((value) => /^(?:austria|at|vienna)$/i.test(value))) return "ineligible"
  const employerScope = allowed.length ? employerGeography(description, job.title, allowed) : undefined
  if (employerScope === "ineligible" || employerScope === "unclear") return employerScope
  if (excluded.length && geographyMatches(`${scope} ${location} ${description}`, excluded, countryCodes)) return "ineligible"
  if (employerScope === "eligible") return workUnclear ? "unclear" : "eligible"
  const explicitRestrictions = /(?:remote(?:ly)?\s+(?:within|in|from|only in|only within)|(?:united states|u\.s\.|usa|us|united kingdom|uk|germany|poland|india|canada|australia|eu|eea|europe|emea)[- ]only|(?:united states|u\.s\.|usa|us|united kingdom|uk|germany|poland|india|canada|australia)[- ]based candidates only|(?:remote\s+)?(?:position|role|work)\s+(?:is\s+)?(?:restricted|limited)\s+to|(?:must|need to|required to)\s+(?:be\s+)?(?:based|located|reside|live)\s+(?:in|within)|(?:candidates|applicants)\s+(?:(?:must|need to|are required to)\s+)?(?:be\s+)?(?:based|located|residing|resident)\s+(?:in|within)|(?:only|exclusively)\s+(?:for\s+)?(?:candidates\s+)?(?:based|located|residing)\s+in)[^.!?\n]{0,100}/gi
  const restrictions = [...description.matchAll(explicitRestrictions)].map((match) => match[0])
  let compatibleRestriction = false
  if (restrictions.length) {
    if (allowed.length) {
      const hasKnownGeography = (value: string) => Object.values(LOCATION_REGIONS).some((pattern) => pattern.test(value)) || employmentCountries(value).length > 0
      const outcomes = restrictions.filter(hasKnownGeography).map((value) => {
        const country = countryScopeCompatibility(value, allowed)
        return country === undefined ? geographyMatches(value, allowed) : country
      })
      if (outcomes.includes(null)) return "unclear"
      if (outcomes.some(Boolean) && outcomes.some((matches) => !matches)) return "unclear"
      if (outcomes.length && !outcomes.some(Boolean)) return "ineligible"
      compatibleRestriction = outcomes.length > 0 && outcomes.every(Boolean)
    }
  }

  const listingScope = `${scope} ${location}`
  // A broad remote scope may describe office locations separately; a named
  // country-only employment scope must include the profile's explicit country.
  const countryCompatibility = countryScopeCompatibility(`${job.remoteScope ?? ""} ${job.location ?? ""}`, allowed)
  if (allowed.length && countryCompatibility === false) {
    // One European office country is not, on its own, a residency
    // restriction: many such roles also hire remotely across the EU.
    const named = employmentCountries(`${job.remoteScope ?? ""} ${job.location ?? ""}`)
    if (named.length && named.every(isEuropeanCountry) && named.every((country) => countryAllowed(country, allowed))) {
      if (euWideWorkStatement(description, allowed)) return workUnclear ? "unclear" : "eligible"
      // "Germany only", or one field pairing remote with the country
      // ("Remote Germany", "All France (remote)"), restricts the role.
      const restricted = /\b(?:only|restricted|limited)\b/i.test(listingScope)
        || [job.remoteScope ?? "", job.location ?? ""].some((field) => /\bremote\b/i.test(field) && employmentCountries(field).length > 0)
      if (named.length === 1 && !restricted) return "unclear"
    }
    return "ineligible"
  }
  if (allowed.length && countryCompatibility === null) return "unclear"
  if (countryCompatibility === true) return workUnclear ? "unclear" : "eligible"
  if (/\b(?:worldwide|global(?:ly)?|anywhere)\b/i.test(listingScope) && !restrictions.length) return workUnclear ? "unclear" : "eligible"
  const hasExplicitGeo = Object.values(LOCATION_REGIONS).some((pattern) => pattern.test(listingScope))
    || /\b(?:austria|germany|france|poland|ireland|netherlands|spain|italy|portugal|sweden|finland|denmark|belgium|switzerland|norway|uk|united kingdom|czechia|romania|bulgaria|croatia|greece|hungary|lithuania|latvia|estonia|slovakia|slovenia)\b/i.test(listingScope)
    || countryCodes.length > 0
    || cityCountries(listingScope).length > 0
  if (hasExplicitGeo && allowed.length && !geographyMatches(listingScope, allowed, countryCodes)) return "ineligible"
  if (hasExplicitGeo && (!allowed.length || geographyMatches(listingScope, allowed, countryCodes))) return workUnclear ? "unclear" : "eligible"
  if (compatibleRestriction) return workUnclear ? "unclear" : "eligible"
  if (!allowed.length) return workUnclear ? "unclear" : "eligible"
  if (allowed.length && (/\b(?:worldwide|anywhere in the world|anywhere)\b/i.test(listingScope) || WORK_ANYWHERE.test(description)) && !restrictions.length) return workUnclear ? "unclear" : "eligible"
  return "unclear"
}

export function classifyLanguageEligibility(job: DiscoveredJob, profile: SearchProfileRecord): "eligible" | "ineligible" | "unclear" {
  const definition = profile.definition ?? {}
  const constraints = Array.isArray(definition.language_constraints) ? definition.language_constraints : []
  const accepted = [
    ...values(definition, "accepted_languages", "accepted_languages"),
    ...constraints.filter((item) => item && item.required !== false).map((item) => String(item.language ?? "")),
    ...(definition.english_only === true ? ["English"] : []),
  ].map(normalized).filter(Boolean)
  if (!accepted.length) return "eligible"
  const languageAliases: Record<string, string[]> = { english: ["english"], german: ["german", "deutsch"], french: ["french", "français", "francais"], spanish: ["spanish", "español", "espanol"] }
  const description = (job.description ?? "").replace(/<[^>]*>/g, " ")
  const required = Object.entries(languageAliases).filter(([, names]) => names.some((name) => new RegExp(`\\b${name}\\b.*\\b(required|essential|mandatory|fluent|proficient)\\b`, "i").test(description))).map(([language]) => language)
  if (/\bDeutschkenntnisse|Deutsch erforderlich|fließend Deutsch\b/i.test(description)) required.push("german")
  if (required.length) return required.every((language) => accepted.some((item) => item.includes(language))) ? "eligible" : "ineligible"
  const detected = postingLanguage(description)
  if (detected === "english") return accepted.some((item) => item.includes("english")) ? "eligible" : "ineligible"
  if (detected === "non_english") {
    const markers: Record<string, Set<string>> = {
      german: new Set("der die das und mit für fuer ist sind werden wir sie eine einen auf im von zu den dem auch nicht erforderlich kenntnisse bewerbung ihre unser".split(" ")),
      french: new Set("les des une dans avec pour nous vous votre notre sont est équipe equipe poste travail".split(" ")),
      spanish: new Set("los las una para con nuestro nuestra experiencia equipo trabajo requisitos".split(" ")),
    }
    const words = description.toLocaleLowerCase().match(/[\p{L}]+/gu) ?? []
    const likely = Object.entries(markers).filter(([, wordsForLanguage]) => words.filter((word) => wordsForLanguage.has(word)).length >= 6).map(([language]) => language)
    if (!likely.length) return "unclear"
    return likely.some((language) => accepted.some((item) => item.includes(language))) ? "eligible" : "ineligible"
  }
  return "unclear"
}

// In free text "contract" and "B2B" are usually not about the job ("smart
// contract platforms", "employment contract", "contract managers", "B2B SaaS"),
// so the description only counts as contract evidence in an employment context.
// Keep in sync with _CONTRACT_EMPLOYMENT_CONTEXT in matching/job_eligibility.py.
const CONTRACT_DURATION = String.raw`(?:\d+\s*[- ]?\s*(?:months?|weeks?|years?)|fixed[- ]term|freelance|b2b|short[- ]term|long[- ]term|temporary|rolling)`
const CONTRACT_EMPLOYMENT_CONTEXT = new RegExp(String.raw`(?<!\w)(?:`
  + String.raw`contract[- ]to[- ]hire`
  + String.raw`|${CONTRACT_DURATION}[- ]contracts?`
  + String.raw`|contract\s+(?:role|position|job|basis|assignment|engagement|opportunity|employment|work)`
  + String.raw`|on\s+an?\s+(?:${CONTRACT_DURATION}\s+)?contract(?:or)?`
  + String.raw`|(?:employment|job|engagement|contract|work|position)\s+type\s*[:\-\u2013]\s*(?:b2b|contract|contractor|freelance|freelancer|independent\s+contractor)`
  + String.raw`|(?:as\s+an?|independent|b2b|freelance)\s+contractor`
  + String.raw`|contractor\s+(?:role|position|agreement|basis|engagement|contract)`
  + String.raw`|b2b\s+(?:contract|agreement|cooperation|collaboration|basis|engagement|contractor|model|relationship)`
  + String.raw`|freelancer?\s+(?:role|position|basis|contract|project|engagement|assignment|opportunity)`
  + String.raw`|as\s+an?\s+freelancer`
  + String.raw`)(?!\w)`, "gi")
// Privacy-policy boilerplate ("employment or an independent contractor role").
const CONTRACT_BOILERPLATE_BEFORE = /(?:employment|employees?|staff|workers?)\s+or\s+(?:an?\s+)?$/i
// A delimited title qualifier ("Security Architect - Contract"), never "Smart Contract Auditor".
const CONTRACT_TITLE = /(?:(?:^|[-\u2013\u2014(|,/:]\s*)(?:contract|contractor|freelance|freelancer)(?:\s+(?:role|position|basis))?\s*(?=$|[)\-\u2013\u2014|,/])|^\s*freelancer?\b)/i
const EMPLOYMENT_TYPE_ALIASES: Record<string, string[]> = { contract: ["contract", "contractor", "b2b", "freelance", "freelancer", "independent contractor"], permanent: ["permanent", "regular employee", "indefinite"], full_time: ["full time", "full-time", "fulltime"], part_time: ["part time", "part-time", "parttime"], temporary: ["temporary", "fixed term", "fixed-term"], internship: ["internship", "intern"] }

function hasContractEmploymentContext(text: string): boolean {
  return [...text.matchAll(CONTRACT_EMPLOYMENT_CONTEXT)].some((match) =>
    !CONTRACT_BOILERPLATE_BEFORE.test(text.slice(Math.max(0, (match.index ?? 0) - 40), match.index ?? 0)))
}

/** Structured source type on any alias; description contract only in an employment context; title as a qualifier. */
export function detectedEmploymentTypes(employmentType: string | null | undefined, description: string | null | undefined, title?: string | null): string[] {
  const inStructured = wholeTermMatcher((employmentType ?? "").toLocaleLowerCase())
  const descriptionText = (description ?? "").toLocaleLowerCase()
  const inDescription = wholeTermMatcher(descriptionText)
  const found = new Set(Object.entries(EMPLOYMENT_TYPE_ALIASES).filter(([kind, terms]) =>
    terms.some(inStructured) || (kind !== "contract" && terms.some(inDescription))).map(([kind]) => kind))
  if (hasContractEmploymentContext(descriptionText) || CONTRACT_TITLE.test(title ?? "")) found.add("contract")
  return Object.keys(EMPLOYMENT_TYPE_ALIASES).filter((kind) => found.has(kind))
}

export function classifyEmploymentType(job: DiscoveredJob, profile: SearchProfileRecord): "eligible" | "ineligible" | "unclear" {
  const definition = profile.definition ?? {}
  const accepted = [...values(definition, "accepted_employment_types", "accepted_employment_types"), ...values(definition, "employment_types", "employment_types")].map(normalized)
  const excluded = values(definition, "excluded_employment_types", "excluded_employment_types").map(normalized)
  const found = detectedEmploymentTypes(job.employmentType, job.description, job.title)
  if (found.some((kind) => excluded.some((term) => term.replace(/[ -]/g, "_") === kind))) return "ineligible"
  if (!accepted.length) return "eligible"
  if (!found.length) return "unclear"
  return found.some((kind) => accepted.some((term) => term.replace(/[ -]/g, "_") === kind)) ? "eligible" : "ineligible"
}

export function classifySeniority(title: string, profile: SearchProfileRecord): "eligible" | "ineligible" | "unclear" {
  const definition = profile.definition ?? {}
  const accepted = unique([
    ...values(definition, "target_seniority", "target_seniority"),
    ...values(definition, "accepted_seniority", "accepted_seniority"),
  ]).map(normalized)
  const excluded = values(definition, "excluded_seniority", "excluded_seniority").map(normalized)
  const aliases: Record<string, string[]> = { intern: ["intern", "internship"], junior: ["junior", "entry level", "graduate"], mid: ["mid", "mid-level", "intermediate"], senior: ["senior"], staff: ["staff"], principal: ["principal"], lead: ["lead"], manager: ["manager"], director: ["director"], executive: ["vice president", "vp", "chief"] }
  const inTitle = wholeTermMatcher(title)
  const found = Object.entries(aliases).filter(([, terms]) => terms.some(inTitle)).map(([level]) => level)
  if (found.some((level) => excluded.includes(level))) return "ineligible"
  if (!accepted.length) return "eligible"
  if (!found.length) return "unclear"
  return found.some((level) => accepted.includes(level)) ? "eligible" : "ineligible"
}

/** Final post-hydration gate; lifecycle, JD completeness, and user eligibility remain separate. */
export function evaluateFinalJobEligibility(job: DiscoveredJob, profile: SearchProfileRecord): FinalJobEligibility {
  const role = classifyTargetRoleAfterDescription(job.title, job.descriptionKind === "full" ? job.description : null, profile)
  const location = classifyLocationEligibility(job, profile)
  const language = classifyLanguageEligibility(job, profile)
  const employmentType = classifyEmploymentType(job, profile)
  const seniority = classifySeniority(job.title, profile)
  const metadataIssues = job.metadataIssues ?? jobMetadataIssues(job.company, job.title)
  const metadataUnresolved = metadataIssues.length > 0
  return {
    role,
    location,
    language,
    employmentType,
    seniority,
    metadata_unresolved: metadataUnresolved,
    metadata_issues: metadataIssues,
    actionable: job.validation?.status === "active"
      && !metadataUnresolved
      && role === "target_match"
      && location === "eligible"
      && language === "eligible"
      && employmentType === "eligible"
      && seniority === "eligible",
  }
}

/** Apply only user/profile discovery constraints; this is not candidate matching. */
export function passesSearchProfile(job: DiscoveredJob, profile: SearchProfileRecord): boolean {
  const result = evaluateFinalJobEligibility(job, profile)
  return result.role !== "unrelated" && result.role !== "excluded"
    && result.location !== "ineligible"
    && result.language !== "ineligible"
    && result.employmentType !== "ineligible"
    && result.seniority !== "ineligible"
}

function statusFor(job: DiscoveredJob): AssociationOutcome {
  if (job.validation?.status === "expired") return "expired"
  if (job.validation?.status === "validation_failed") return "validation_failed"
  if (job.validation?.status === "uncertain") return "unknown"
  return "rediscovered"
}

function findSuppressedExistingJob(
  rows: Array<Record<string, unknown>>,
  job: DiscoveredJob,
): Record<string, unknown> | undefined {
  const sourceJobId = job.sourceJobId == null ? null : String(job.sourceJobId)
  const sourceUrl = job.sourceUrl ?? job.applicationUrl ?? null
  if (sourceJobId) {
    const sameSourceIdentity = rows.find((row) =>
      String(row.source ?? "") === job.source
      && row.source_job_id != null
      && String(row.source_job_id) === sourceJobId,
    )
    if (sameSourceIdentity) return sameSourceIdentity
  }
  if (sourceUrl) {
    const sameUrl = rows.find((row) => row.source_url === sourceUrl || row.application_url === sourceUrl)
    if (sameUrl) return sameUrl
  }
  if (!sourceJobId && !sourceUrl) {
    const normalize = (value: unknown) => String(value ?? "").trim().replace(/\s+/g, " ").toLocaleLowerCase()
    return rows.find((row) =>
      row.source_job_id == null
      && row.source_url == null
      && normalize(row.company) === normalize(job.company)
      && normalize(row.title) === normalize(job.title),
    )
  }
  return undefined
}
