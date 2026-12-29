import test from "node:test";
import assert from "node:assert/strict";
import { buildCodeMessages, scanSources, main, updateSourceHealth, encodeState } from "../src/sync.js";
import { YAR_URL, YAR_PUBLIC_URL } from "../src/monitor.js";
import { parseBahamutPage } from "../src/bahamut.js";
import { reconcileAutomaticState } from "../src/combined-state.js";

test("codes appear once in normal text with a masked source link and no embed", () => {
  const entries = [{ code: "SK6HFW6T3T", status: "unverified" }];
  const source = { source: "bahamut", floor: 364, url: "https://forum.gamer.com.tw/Co.php?bsn=75703&sn=10364" };
  const payload = buildCodeMessages("發現新兌換碼", entries, source)[0];
  assert.equal(payload.content,
    `**發現新兌換碼**\n\n\`SK6HFW6T3T\`\n\n[巴哈姆特第 364 樓](${source.url})`);
  assert.doesNotMatch(payload.content, /玩家分享|尚未驗證/);
  assert.equal(payload.embeds, undefined);
  const yar = buildCodeMessages("發現新兌換碼", entries)[0];
  assert.ok(yar.content.endsWith(`[YAR 兌換碼清單](${YAR_PUBLIC_URL})`));
  assert.equal(yar.embeds, undefined);
});

test("one source failure keeps the other; both failures produce a visible error", async () => {
  const yar = [{ code: "KNOWN2026", status: "active" }];
  const output = await scanSources(null, {
    fetchYar: async () => yar,
    fetchBahamut: async () => { throw new Error("HTTP 403"); },
  });
  assert.deepEqual(output.yarEntries, yar);
  assert.equal(output.bahamut, null);
  assert.match(output.failures[0], /403/);
  await assert.rejects(scanSources(null, {
    fetchYar: async () => { throw new Error("offline"); },
    fetchBahamut: async () => { throw new Error("HTTP 403"); },
  }), /All configured sources failed/);
});

test("one reply produces one text message with all unseen codes, omitting duplicates and expired codes", () => {
  const html = `<section data-sn="10364"><a data-floor="364"></a><article><div class="c-article__content">
    SK6HFW6T3T<br>JN6NNWJN33<br>EEQJMDMJHX<br>sk6hfw6t3t<br>HM0820
  </div></article></section>`;
  const page = parseBahamutPage(html);
  const old = {
    initialized: true, scannedSourceUrl: YAR_URL,
    codes: [{ code: "JN6NNWJN33", status: "active" }],
    expiredCodes: ["HM0820"],
    bahamut: { initialized: true, lastFloor: 363 },
  };
  const result = reconcileAutomaticState(old, {
    yarEntries: null, bahamut: { posts: page.posts, lastFloor: 364, pagesRead: 1 },
  }, "2026-09-28T04:10:00Z");
  assert.equal(result.announcements.length, 1);
  const source = result.announcements[0];
  const messages = buildCodeMessages("發現新兌換碼", source.entries, source);
  assert.equal(messages.length, 1);
  assert.equal(messages[0].embeds, undefined);
  assert.deepEqual([...messages[0].content.matchAll(/`([^`]+)`/g)].map((match) => match[1]),
    ["SK6HFW6T3T", "EEQJMDMJHX"]);
  assert.ok(messages[0].content.endsWith(`[巴哈姆特第 364 樓](${source.url})`));
});

test("long multi-code replies respect the 2000-character content limit without losing or truncating codes", () => {
  const entries = Array.from({ length: 400 }, (_, i) => ({ code: `TEST${String(i).padStart(28, "0")}` }));
  const source = { source: "bahamut", floor: 364,
    url: "https://forum.gamer.com.tw/Co.php?bsn=75703&sn=10364" };
  const messages = buildCodeMessages("🎁 發現新兌換碼", entries, source);
  assert.ok(messages.length > 1);
  const visibleCodes = [];
  for (const message of messages) {
    assert.ok(message.content.length <= 2000);
    assert.equal(message.embeds, undefined);
    assert.ok(message.content.endsWith(`[巴哈姆特第 364 樓](${source.url})`));
    const codes = [...message.content.matchAll(/`([^`]+)`/g)].map((match) => match[1]);
    visibleCodes.push(...codes);
  }
  assert.deepEqual(visibleCodes, entries.map((entry) => entry.code));
});

const sourceUpdatedAt = new Date().toISOString();

function installEnvironment(t, overrides) {
  const values = {
    GH_REPOSITORY: "example/repo", GH_STATE_TOKEN: "test-only-token",
    DISCORD_WEBHOOK_URL: "https://discord.com/api/webhooks/123/test_only_webhook_value_0000",
    DISCORD_WEBHOOK_URLS: "",
    MANUAL_CODES: "", DRY_RUN: "false", SOURCE_SCAN_ENABLED: "true",
    BAHAMUT_SCAN_ENABLED: "true", BAHAMUT_MAX_PAGES: "8", GITHUB_STEP_SUMMARY: "",
    ...overrides,
  };
  const old = Object.fromEntries(Object.keys(values).map((key) => [key, process.env[key]]));
  Object.assign(process.env, values);
  t.after(() => { for (const [key, value] of Object.entries(old)) {
    if (value === undefined) delete process.env[key]; else process.env[key] = value;
  } });
}

const previous = {
  initialized: true, scannedSourceUrl: YAR_URL,
  codes: [{ code: "KNOWN2026", status: "active" }],
  bahamut: { initialized: true, lastFloor: 363 },
};
const issue = { number: 1, title: "[WWM Monitor] State - do not edit",
  body: `<!-- wwm-code-state:start -->\n\`\`\`json\n${JSON.stringify(previous)}\n\`\`\`\n<!-- wwm-code-state:end -->` };

test("preview reads source content but never writes state or calls Discord", async (t) => {
  installEnvironment(t, { DRY_RUN: "true", DISCORD_WEBHOOK_URL: "" });
  const mutations = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    if (options.method && options.method !== "GET") mutations.push(String(url));
    const host = new URL(url).hostname;
    if (host === "api.github.com") return Response.json([issue]);
    if (["codes-feed.yar.gg", "wwmcodes.com", "codes.yar.gg"].includes(host)) return Response.json({ updatedAt: sourceUpdatedAt, active: [{ code: "SK6HFW6T3T" }], expired: [] });
    if (host === "forum.gamer.com.tw") return new Response("blocked", { status: 403 });
    throw new Error("Unexpected request");
  });
  await main();
  assert.deepEqual(mutations, []);
});

test("Discord failure leaves state and cursor untouched so the notification can retry", async (t) => {
  installEnvironment(t, { MANUAL_CODES: "SK6HFW6T3T" });
  const mutations = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([issue]);
    if (host === "discord.com") return new Response("unavailable", { status: 503 });
    mutations.push(String(url));
    throw new Error("Unexpected write");
  });
  await assert.rejects(main(), /All Discord webhooks failed/);
  assert.deepEqual(mutations, []);
});

test("a normal automatic run posts Bahamut text with previews suppressed before saving its cursor", async (t) => {
  installEnvironment(t, {});
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([issue]);
    if (["codes-feed.yar.gg", "wwmcodes.com", "codes.yar.gg"].includes(host)) return Response.json({ updatedAt: sourceUpdatedAt, active: [{ code: "KNOWN2026" }], expired: [] });
    if (host === "forum.gamer.com.tw") return new Response(`
      <section data-sn="10363"><a data-floor="363"></a><article><div class="c-article__content">謝謝</div></article></section>
      <section data-sn="10364"><a data-floor="364"></a><article><div class="c-article__content">sk6hfw6t3t</div></article></section>`);
    if (host === "discord.com") {
      calls.push("discord");
      const payload = JSON.parse(options.body);
      assert.deepEqual(payload.allowed_mentions, { parse: [] });
      assert.equal(payload.embeds, undefined);
      assert.equal(payload.flags, 4);
      assert.match(payload.content, /`SK6HFW6T3T`/);
      assert.ok(payload.content.endsWith("[巴哈姆特第 364 樓](https://forum.gamer.com.tw/Co.php?bsn=75703&sn=10364)"));
      return new Response(null, { status: 204 });
    }
    if (host === "api.github.com" && options.method === "PATCH") {
      calls.push("state");
      const body = JSON.parse(options.body).body;
      assert.match(body, /"lastFloor": 364/);
      assert.match(body, /SK6HFW6T3T/);
      return Response.json({ number: 1 });
    }
    throw new Error("Unexpected request");
  });
  await main();
  assert.deepEqual(calls, ["discord", "state"]);
});

test("YAR automatic announcements carry the code in normal message content", async (t) => {
  installEnvironment(t, { BAHAMUT_SCAN_ENABLED: "false" });
  const messages = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([issue]);
    if (["codes-feed.yar.gg", "wwmcodes.com", "codes.yar.gg"].includes(host)) return Response.json({
      updatedAt: sourceUpdatedAt, active: [{ code: "KNOWN2026" }, { code: "SK6HFW6T3T" }], expired: [],
    });
    if (host === "discord.com") {
      messages.push(JSON.parse(options.body));
      return new Response(null, { status: 204 });
    }
    if (host === "api.github.com" && options.method === "PATCH") return Response.json({ number: 1 });
    throw new Error("Unexpected request");
  });
  await main();
  assert.equal(messages.length, 1);
  assert.match(messages[0].content, /`SK6HFW6T3T`/);
  assert.doesNotMatch(messages[0].content, /KNOWN2026/);
  assert.ok(messages[0].content.endsWith(`[YAR 兌換碼清單](${YAR_PUBLIC_URL})`));
  assert.equal(messages[0].embeds, undefined);
  assert.equal(messages[0].flags, 4);
});

test("manual reports send identical text and masked links without embeds to every configured webhook", async (t) => {
  const urls = [
    "https://discord.com/api/webhooks/123/test_only_webhook_value_0000",
    "https://discord.com/api/webhooks/456/test_only_webhook_value_0001",
    "https://discord.com/api/webhooks/789/test_only_webhook_value_0002",
  ];
  // The user's existing singular secret also accepts multiple lines.
  installEnvironment(t, { DISCORD_WEBHOOK_URL: [...urls, urls[0]].join("\n"),
    MANUAL_CODES: "SK6HFW6T3T,EEQJMDMJHX,sk6hfw6t3t,KNOWN2026" });
  const deliveries = [];
  let stateWrites = 0;
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([issue]);
    if (host === "discord.com") {
      deliveries.push({ url: String(url), payload: JSON.parse(options.body) });
      return new Response(null, { status: 204 });
    }
    if (host === "api.github.com" && options.method === "PATCH") {
      stateWrites += 1;
      return Response.json({ number: 1 });
    }
    throw new Error("Unexpected request");
  });
  await main();
  assert.deepEqual(deliveries.map((item) => item.url), urls);
  assert.equal(stateWrites, 1);
  for (const { payload } of deliveries) {
    assert.deepEqual(payload, deliveries[0].payload);
    assert.deepEqual(payload.allowed_mentions, { parse: [] });
    assert.equal(payload.embeds, undefined);
    assert.equal(payload.flags, 4);
    assert.ok(payload.content.endsWith(`[YAR 兌換碼清單](${YAR_PUBLIC_URL})`));
    assert.match(payload.content, /玩家回報新兌換碼/);
    assert.deepEqual([...payload.content.matchAll(/`([^`]+)`/g)].map((match) => match[1]),
      ["sk6hfw6t3t", "EEQJMDMJHX"]);
  }
});

test("initialization sends only text and a masked link without announcing existing codes", async (t) => {
  installEnvironment(t, { BAHAMUT_SCAN_ENABLED: "false" });
  const messages = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([]);
    if (["codes-feed.yar.gg", "wwmcodes.com", "codes.yar.gg"].includes(host)) return Response.json({ updatedAt: sourceUpdatedAt, active: [{ code: "KNOWN2026" }], expired: [] });
    if (host === "discord.com") {
      messages.push(JSON.parse(options.body));
      return new Response(null, { status: 204 });
    }
    if (host === "api.github.com" && options.method === "POST") return Response.json({ number: 1 });
    throw new Error("Unexpected request");
  });
  await main();
  assert.equal(messages.length, 1);
  assert.match(messages[0].content, /兌換碼監控已建立/);
  assert.match(messages[0].content, /已建立 1 組兌換碼基準資料/);
  assert.doesNotMatch(messages[0].content, /KNOWN2026/);
  assert.ok(messages[0].content.endsWith(`[YAR 兌換碼清單](${YAR_PUBLIC_URL})`));
  assert.equal(messages[0].embeds, undefined);
  assert.equal(messages[0].flags, 4);
});

test("the new API fallback recovers three missing codes, preserves deduplication, and records freshness", async (t) => {
  installEnvironment(t, { BAHAMUT_SCAN_ENABLED: "false" });
  const codes = ["DQYCJCKJED", "JIANGNAN25", "ESWAQTKQXF"];
  let saved = previous;
  const messages = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) {
      return Response.json([{ ...issue, body: `<!-- wwm-code-state:start -->\n\`\`\`json\n${JSON.stringify(saved)}\n\`\`\`\n<!-- wwm-code-state:end -->` }]);
    }
    if (host === "codes-feed.yar.gg" || host === "codes.yar.gg") return new Response("unavailable", { status: 403 });
    if (host === "wwmcodes.com") return Response.json({
      updatedAt: sourceUpdatedAt,
      active: ["KNOWN2026", ...codes].map((code) => ({ code })),
      expired: [{ code: "OLD2026" }],
    });
    if (host === "discord.com") {
      messages.push(JSON.parse(options.body).content);
      return new Response(null, { status: 204 });
    }
    if (host === "api.github.com" && options.method === "PATCH") {
      saved = JSON.parse(JSON.parse(options.body).body.match(/\`\`\`json\s*([\s\S]*?)\s*\`\`\`/)[1]);
      return Response.json({ number: 1 });
    }
    throw new Error("Unexpected request");
  });
  await main();
  assert.equal(messages.length, 1);
  for (const code of codes) {
    assert.ok(messages[0].includes(code));
    assert.ok(saved.seenCodes.includes(code));
  }
  assert.doesNotMatch(messages[0], /KNOWN2026|OLD2026/);
  assert.equal(saved.yar.sourceUpdatedAt, sourceUpdatedAt);
  assert.equal(saved.yar.endpoint, "public API");
  assert.deepEqual(saved.bahamut, previous.bahamut);
  await main();
  assert.equal(messages.length, 1);
});

test("a source outage is visible even if Bahamut succeeds, preserving old YAR state", async (t) => {
  installEnvironment(t, {});
  let saved;
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([issue]);
    if (["codes-feed.yar.gg", "wwmcodes.com", "codes.yar.gg"].includes(host)) return new Response("unavailable", { status: 403 });
    if (host === "forum.gamer.com.tw") return new Response(`<section data-sn="10363"><a data-floor="363"></a><article><div class="c-article__content">謝謝</div></article></section>`);
    if (host === "api.github.com" && options.method === "PATCH") {
      saved = JSON.parse(JSON.parse(options.body).body.match(/\`\`\`json\s*([\s\S]*?)\s*\`\`\`/)[1]);
      return Response.json({ number: 1 });
    }
    throw new Error("Unexpected request");
  });
  await assert.rejects(main(), /Source unavailable or stale: YAR/);
  assert.equal(saved.scannedSourceUrl, previous.scannedSourceUrl);
  assert.deepEqual(saved.codes, previous.codes);
  assert.equal(saved.bahamut.lastFloor, 363);
});

test("same source outage alerts once, reminders after six hours and recovery resets it", () => {
  const snapshot = { attempted: ["YAR", "Bahamut"], failures: ["YAR: HTTP 403"] };
  const started = updateSourceHealth({}, snapshot, "2026-12-29T12:00:00Z");
  assert.deepEqual(started.alerts, ["YAR"]);
  const repeated = updateSourceHealth(started.health, { ...snapshot, failures: ["YAR: HTTP 404"] }, "2026-12-29T12:10:00Z");
  assert.deepEqual(repeated.alerts, []);
  assert.deepEqual(repeated.health, started.health);
  const allDown = updateSourceHealth(repeated.health, { ...snapshot, failures: ["YAR: HTTP 403", "Bahamut: HTTP 503"] }, "2026-12-29T12:20:00Z");
  assert.deepEqual(allDown.alerts, ["Bahamut"]);
  const reminder = updateSourceHealth(allDown.health, snapshot, "2026-12-29T18:00:00Z");
  assert.deepEqual(reminder.alerts, ["YAR"]);
  assert.deepEqual(reminder.recovered, ["Bahamut"]);
  const recovery = updateSourceHealth(reminder.health, { ...snapshot, failures: [] }, "2026-12-29T18:10:00Z");
  assert.deepEqual(recovery.health, {});
  assert.deepEqual(recovery.recovered, ["YAR"]);
  assert.deepEqual(updateSourceHealth(recovery.health, snapshot, "2026-12-29T18:20:00Z").alerts, ["YAR"]);
});

test("total outage persists health only, maintains all history, suppresses repeat notification, and catches up once", async (t) => {
  installEnvironment(t, {});
  let saved = { ...previous, seenCodes: ["KNOWN2026", "OLD2026"], expiredCodes: ["OLD2026"], yar: { sourceUpdatedAt } };
  const original = structuredClone(saved);
  let recovered = false;
  const messages = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([{ ...issue, body: '<!-- wwm-code-state:start -->\n```json\n' + JSON.stringify(saved) + '\n```\n<!-- wwm-code-state:end -->' }]);
    if (host === "api.github.com" && options.method === "PATCH") {
      saved = JSON.parse(JSON.parse(options.body).body.match(/```json\s*([\s\S]*?)\s*```/)[1]);
      return Response.json({ number: 1 });
    }
    if (host === "codes-feed.yar.gg" && recovered) return Response.json({
      updatedAt: sourceUpdatedAt, active: ["KNOWN2026", "OLD2026", "NEW2026"].map(code => ({code})), expired: [],
    });
    if (host === "forum.gamer.com.tw" && recovered) return new Response('<section data-sn="10363"><a data-floor="363"></a><article><div class="c-article__content">謝謝</div></article></section>');
    if (host === "discord.com") { messages.push(JSON.parse(options.body).content); return new Response(null, { status: 204 }); }
    return new Response("blocked", {status: 403});
  });
  await assert.rejects(main(), /Source unavailable or stale: YAR, Bahamut/);
  const {sourceHealth, ...history} = saved;
  assert.deepEqual(history, original);
  assert.deepEqual(Object.keys(sourceHealth), ["YAR", "Bahamut"]);
  await main();
  assert.equal(messages.length, 0);
  recovered = true;
  await main();
  assert.equal(messages.length, 1);
  assert.match(messages[0], /NEW2026/);
  assert.doesNotMatch(messages[0], /KNOWN2026|OLD2026/);
  assert.deepEqual(saved.sourceHealth, {});
  assert.equal(saved.scannedSourceUrl, YAR_URL);
  await main();
  assert.equal(messages.length, 1);
});

test("near-limit Issue state is compacted losslessly without deleting seen or expired history", () => {
  const codes = Array.from({length: 2000}, (_, i) => "TESTCODE" + String(i).padStart(5, "0"));
  const state = { initialized: true, scannedSourceUrl: YAR_URL, codes: [], seenCodes: codes, expiredCodes: codes.slice(0, 1100) };
  assert.ok(JSON.stringify(state, null, 2).length > 60_000);
  const body = encodeState(state);
  assert.ok(Buffer.byteLength(body) < 60_000);
  assert.deepEqual(JSON.parse(body.match(/```json\s*([\s\S]*?)\s*```/)[1]), state);
});
