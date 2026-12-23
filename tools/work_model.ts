export type WorkModel = "remote" | "hybrid" | "onsite" | "unknown"

export interface WorkModelEvidence {
  title?: string | null
  location?: string | null
  remoteScope?: string | null
  description?: string | null
  structuredWorkModel?: string | null
}

// Keep these patterns in sync with matching/work_model.py.
const HYBRID = new RegExp(String.raw`\b(?:hybrid (?:role|position|job|working model)|hybrid (?:in|based in) [A-Z][^.!?\n]{0,60}|(?:role|position|job|work(?:ing)? model|workplace type)\s*(?::|is|—|-)\s*hybrid|\d+\s+days?\s+in(?: the)? office[^.!?\n]{0,80}\d+\s+days?\s+remote`
  + String.raw`|\d+(?:[-/]\d+)?\s*(?:days?|x)\s*(?:a|per|each|every)\s*week\s*(?:in|at)\s*(?:the\s+|our\s+)?(?:office|support cent(?:re|er)|site|hub)`
  + String.raw`|(?:in|at)\s+(?:the|our)\s+office\s+(?:at least\s+|minimum\s+)?(?:\d+|one|two|three|four|once|twice)\b`
  + String.raw`|in[- ]office\s+(?:expectation|minimum\s+(?:\d+|one|two|three|four|once|twice))`
  + String.raw`|(?:at least|minimum)\s+(?:\d+|one|two|three|four)\s+days?\s+(?:a|per)\s+week`
  + String.raw`|\d+\s*%\s+of\s+(?:your|the)\s+(?:working\s+)?week`
  + String.raw`|(?:spend|expected to spend)\s+\d+\s*%[^.!?\n]{0,60}(?:office|locations?|sites?)`
  + String.raw`|based\s+\d+\s+days?\s+(?:a|per)\s+week\s+(?:in|at)`
  + String.raw`|hybrid (?:working|work(?:ing)? (?:policy|model|environment|pattern|arrangement)|opportunity|workplace|office environment|form of work)`
  + String.raw`|(?:we|you)\s+(?:work|will work)\s+in\s+a\s+hybrid\s+way|(?:embracing|operates? an?) hybrid`
  + String.raw`|hybrides arbeitsmodell|anteilig im home ?office|modalit[aà] di lavoro:?\s*ibrid\w*`
  + String.raw`|sede di lavoro:[^.!?\n]{0,40}smart ?working|t[ée]l[ée]travail\w*\s+\d+(?:\/\d+)?\s+jours`
  + String.raw`|\d+\s+jours?\s+de\s+pr[ée]sence|(?:de fa[çc]on|en mode|travail|mod[eè]le) hybride`
  + String.raw`|(?:trabajo|modelo|regime|modalidad) h[ií]brid[oa])\b`, "i")
const ONSITE = new RegExp(String.raw`\b(?:on[- ]?site (?:role|position|job|in\b)|office[- ]based (?:role|position|job)|(?:role|position|job|work(?:ing)? model|workplace type)\s*(?::|is|—|-)\s*(?:on[- ]?site|in[- ]?office)|must work from (?:our|the) [^.!?\n]{0,60}office`
  + String.raw`|(?:you will|you'll) be based in our [^.!?\n]{0,40}office`
  + String.raw`|remote (?:work )?is not (?:available|possible|an option)|no remote (?:work|option)|not a remote (?:role|position|job))\b`, "i")
const REMOTE = new RegExp(String.raw`\b(?:(?:fully|100%|completely|entirely) remote\b|remote[- ]first (?:role|position|job)\b|remote (?:role|position|job)\b|(?:role|position|job|work(?:ing)? model|workplace type|location)\s*(?::|is|—|-)\s*(?:fully )?remote\b|remote (?:within|across|throughout|in|from)\b|work remotely from\b|(?:role|position|job) can be performed remotely from\b|work from anywhere\b`
  + String.raw`|all (?:of )?our (?:roles|positions|jobs) are remote\b|(?:predominantly|primarily|mostly) remote\b`
  + String.raw`|location type\s*:\s*remote\b|100\s*%\s*(?:remoto|home ?office)\b)`, "i")
// Any mention of remote work, however vague. Security vocabulary ("remote code
// execution", "remote access") and hiring logistics ("remote interview") do not count.
const REMOTE_MENTION = new RegExp(String.raw`\b(?:remote(?:ly)?(?![- \/]?(?:code|access|execution|desktop|management|monitoring|operat\w*|controll?ed`
  + String.raw`|exploit\w*|attacks?|connect\w*|sessions?|shell|login|wipe|devices?|endpoints?|administration|servers?`
  + String.raw`|interviews?|onboarding|hiring|recruit\w*)\b)`
  + String.raw`|work(?:ing)? from home|home[- ]?office|tele-?work\w*|telecommut\w*|t[ée]l[ée]travail\w*|teletrabajo`
  + String.raw`|remoto|smart ?working|mobile[ns]? arbeiten|distributed (?:team|company)|work(?:ing)? from anywhere`
  + String.raw`|anywhere in (?:the world|europe|the eu)|(?:hire|hiring|based) anywhere)\b`, "i")

/** True when any listing field mentions remote work, even vaguely. */
export function mentionsRemoteWork(evidence: WorkModelEvidence): boolean {
  const text = `${evidence.title ?? ""}\n${evidence.location ?? ""}\n${evidence.remoteScope ?? ""}\n${evidence.description ?? ""}`.replace(/<[^<>]*>/g, " ")
  if (REMOTE_MENTION.test(text)) return true
  return /\banywhere\b/i.test(`${evidence.location ?? ""} ${evidence.remoteScope ?? ""}`)
}

function roleStatements(value: string): Set<WorkModel> {
  const models = new Set<WorkModel>()
  const text = value.replace(/<[^>]*>/g, " ")
    .replace(/\bThis (?:is )?a (?:Full|Fully|100%)? ?Remote job,? the offer is available from:/gi, "")
  if (HYBRID.test(text)) models.add("hybrid")
  if (ONSITE.test(text)) models.add("onsite")
  if (REMOTE.test(text)) models.add("remote")
  return models
}

function sourceModel(value: string): WorkModel {
  const text = value.trim()
  if (/^(?:hybrid|hybrid work(?:ing)?|hybrid[ ,/-].+)$/i.test(text)) return "hybrid"
  if (/^(?:on[- ]?site|in[- ]?office|office[- ]based)(?:[ ,/-].*)?$/i.test(text)) return "onsite"
  if (/^(?:remote|fully remote|full remote|100% remote)(?:[ ,/-].*)?$/i.test(text)) return "remote"
  if (/(?:\s[-—]\s|\s\/\s)(?:fully |full |100% )?remote$/i.test(text)) return "remote"
  return "unknown"
}

export function classifyWorkModel(evidence: WorkModelEvidence): WorkModel {
  const structured = sourceModel(evidence.structuredWorkModel ?? "")
  if (structured !== "unknown") return structured
  const exact = roleStatements(`${evidence.title ?? ""}\n${evidence.description ?? ""}`)
  if (/\bhybrid\b/i.test(evidence.title ?? "")) exact.add("hybrid")
  if (/\b(?:on[- ]?site|in[- ]?office)\b/i.test(evidence.title ?? "")) exact.add("onsite")
  if (/\bremote\b/i.test(evidence.title ?? "")) exact.add("remote")
  if (exact.size > 1) return "unknown"
  if (exact.size === 1) return [...exact][0]
  const scope = sourceModel(evidence.remoteScope ?? "")
  if (scope !== "unknown") return scope
  return sourceModel(evidence.location ?? "")
}
