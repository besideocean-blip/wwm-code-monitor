import test from "node:test";
import assert from "node:assert/strict";
import { shouldDispatchScan } from "../src/watchdog.js";

const now = Date.parse("2026-12-29T12:00:00Z");
const run = (overrides = {}) => ({head_branch: "main", event: "schedule", status: "completed", conclusion: "success",
  updated_at: new Date(now - 5 * 60_000).toISOString(), ...overrides});
test("watchdog recovers only missing automatic scan, independent of manual reports", () => {
  assert.equal(shouldDispatchScan([], now), true);
  assert.equal(shouldDispatchScan([run()], now), false);
  assert.equal(shouldDispatchScan([run({conclusion:"failure"})], now), false);
  assert.equal(shouldDispatchScan([run({conclusion:"cancelled"})], now), true);
  assert.equal(shouldDispatchScan([run({event:"workflow_dispatch",display_title:"Scan WWM redemption codes"})], now), true);
  assert.equal(shouldDispatchScan([run({event:"workflow_dispatch",display_title:"WWM watchdog scan"})], now), false);
  assert.equal(shouldDispatchScan([run({status:"queued",event:"workflow_dispatch"})], now), false);
  assert.equal(shouldDispatchScan([run({status:"in_progress"})], now), false);
  assert.equal(shouldDispatchScan([run({updated_at: new Date(now - 21 * 60_000).toISOString()})], now), true);
  assert.equal(shouldDispatchScan([run({head_branch:"other"})], now), true);
});
