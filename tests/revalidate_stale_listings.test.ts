import { describe, expect, test } from "bun:test"
import { pruneState, selectStaleCandidates } from "../tools/revalidate_stale_listings"

const now = new Date("2026-11-28T12:00:00Z")
const daysAgo = (days: number) => new Date(now.getTime() - days * 24 * 60 * 60 * 1000).toISOString()
const options = { now, staleDays: 3, recheckDays: 3, max: 10 }

describe("selectStaleCandidates", () => {
  test("picks active listings discovery has not seen recently, stalest first", () => {
    const cards = [
      { id: 1, availability_status: "active", last_seen_at: daysAgo(10) },
      { id: 2, availability_status: "active", last_seen_at: daysAgo(1) },
      { id: 3, availability_status: "active", last_seen_at: daysAgo(40) },
    ]
    expect(selectStaleCandidates(cards, {}, options)).toEqual([3, 1])
  })

  test("skips listings re-checked within the recheck window", () => {
    const cards = [
      { id: 1, availability_status: "active", last_seen_at: daysAgo(10) },
      { id: 2, availability_status: "active", last_seen_at: daysAgo(10) },
    ]
    expect(selectStaleCandidates(cards, { "1": daysAgo(1), "2": daysAgo(5) }, options)).toEqual([2])
  })

  test("skips manual, non-active, undated and duplicate cards, and respects max", () => {
    const cards = [
      { id: 1, availability_status: "active", last_seen_at: daysAgo(10), is_manual: true },
      { id: 2, availability_status: "expired", last_seen_at: daysAgo(10) },
      { id: 3, availability_status: "unknown", last_seen_at: daysAgo(10) },
      { id: 4, availability_status: "active", last_seen_at: null },
      { id: 5, availability_status: "active", last_seen_at: daysAgo(9) },
      { id: 5, availability_status: "active", last_seen_at: daysAgo(9) },
      { id: 6, availability_status: "active", last_seen_at: daysAgo(8) },
    ]
    expect(selectStaleCandidates(cards, {}, options)).toEqual([5, 6])
    expect(selectStaleCandidates(cards, {}, { ...options, max: 1 })).toEqual([5])
  })
})

test("pruneState drops entries older than the retention window", () => {
  expect(pruneState({ "1": daysAgo(2), "2": daysAgo(45), "3": "not a date" }, now)).toEqual({ "1": daysAgo(2) })
})
