import test from "node:test";
import assert from "node:assert/strict";
import { buildCodeMessages, scanSources, main, updateSourceHealth, encodeState } from "../src/sync.js";
import { YAR_URL, YAR_PUBLIC_URL } from "../src/monitor.js";
import { YAR_BOT_ID } from "../src/yar-discord.js";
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
    YAR_SOURCE_MODE: "web", YAR_DISCORD_CHANNEL_ID: "", YAR_DISCORD_READER_TOKEN: "",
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

test("a partial source outage succeeds, sends healthy source codes, and preserves failed source state", async (t) => {
  installEnvironment(t, {});
  let saved;
  const messages = [];
  t.mock.method(globalThis, "fetch", async (url, options = {}) => {
    const host = new URL(url).hostname;
    if (host === "api.github.com" && !options.method) return Response.json([issue]);
    if (["codes-feed.yar.gg", "wwmcodes.com", "codes.yar.gg"].includes(host)) return new Response("unavailable", { status: 403 });
    if (host === "forum.gamer.com.tw") return new Response(`<section data-sn="10363"><a data-floor="363"></a><article><div class="c-article__content">謝謝</div></article></section><section data-sn="10364"><a data-floor="364"></a><article><div class="c-article__content">NEW2026</div></article></section>`);
    if (host === "discord.com") { messages.push(JSON.parse(options.body).content); return new Response(null, { status: 204 }); }
    if (host === "api.github.com" && options.method === "PATCH") {
      saved = JSON.parse(JSON.parse(options.body).body.match(/\`\`\`json\s*([\s\S]*?)\s*\`\`\`/)[1]);
      return Response.json({ number: 1 });
    }
    throw new Error("Unexpected request");
  });
  await main();
  assert.equal(saved.scannedSourceUrl, previous.scannedSourceUrl);
  assert.deepEqual(saved.codes.find(code => code.code === "KNOWN2026"), previous.codes[0]);
  assert.ok(saved.seenCodes.includes("NEW2026"));
  assert.equal(saved.bahamut.lastFloor, 364);
  assert.equal(messages.length, 1);
  assert.match(messages[0], /NEW2026/);
  assert.ok(saved.sourceHealth.YAR.firstFailureAt);
});

test("same source outage alerts once, even across recovery and different HTTP errors", () => {
  const snapshot = { attempted: ["YAR", "Bahamut"], failures: ["YAR: HTTP 403"] };
  const started = updateSourceHealth({}, snapshot, "2026-12-29T12:00:00Z");
  assert.deepEqual(started.alerts, ["YAR"]);
  const repeated = updateSourceHealth(started.health, { ...snapshot, failures: ["YAR: HTTP 404"] }, "2026-12-29T12:10:00Z");
  assert.deepEqual(repeated.alerts, []);
  assert.deepEqual(repeated.health, started.health);
  const allDown = updateSourceHealth(repeated.health, { ...snapshot, failures: ["YAR: HTTP 403", "Bahamut: HTTP 503"] }, "2026-12-29T12:20:00Z");
  assert.deepEqual(allDown.alerts, ["Bahamut"]);
  assert.equal(allDown.totalAlert, true);
  const flap = updateSourceHealth(allDown.health, { ...snapshot, failures: [] }, "2026-12-29T12:30:00Z");
  assert.deepEqual(flap.recovered, ["YAR", "Bahamut", "allSources"]);
  assert.deepEqual(flap.health.YAR, { lastAlertAt: started.health.YAR.lastAlertAt });
  const relapse = updateSourceHealth(flap.health, { ...snapshot, failures: ["YAR: HTTP 503", "Bahamut: HTTP 403"] }, "2026-12-29T12:40:00Z");
  assert.deepEqual(relapse.alerts, []);
  assert.equal(relapse.totalAlert, false);
  const reminder = updateSourceHealth(allDown.health, snapshot, "2026-12-29T18:00:00Z");
  assert.deepEqual(reminder.alerts, ["YAR"]);
  assert.deepEqual(reminder.recovered, ["Bahamut", "allSources"]);
  const renewed = updateSourceHealth(reminder.health, { ...snapshot, failures: ["YAR: HTTP 403", "Bahamut: HTTP 503"] }, "2026-12-29T18:20:00Z");
  assert.equal(renewed.totalAlert, true);
  const recovery = updateSourceHealth(reminder.health, { ...snapshot, failures: [] }, "2026-12-29T18:10:00Z");
  assert.deepEqual(recovery.recovered, ["YAR"]);
  assert.deepEqual(updateSourceHealth(recovery.health, snapshot, "2026-12-29T18:20:00Z").alerts, []);
  assert.deepEqual(updateSourceHealth(recovery.health, { ...snapshot, failures: [] }, "2026-12-30T00:20:00Z").health, {});
});

test("successful fallback endpoint warnings share the persistent source cooldown", () => {
  const snapshot = { attempted: ["YAR"], failures: [], warnings: ["YAR: public feed returned HTTP 403"] };
  const first = updateSourceHealth({}, snapshot, "2026-12-29T12:00:00Z");
  assert.deepEqual(first.alerts, ["YAR"]);
  assert.equal(first.totalAlert, false);
  const repeat = updateSourceHealth(first.health, snapshot, "2026-12-29T12:10:00Z");
  assert.deepEqual(repeat.alerts, []);
  const outage = updateSourceHealth(repeat.health, { ...snapshot, failures: ["YAR: unavailable"], warnings: [] }, "2026-12-29T12:20:00Z");
  assert.equal(outage.totalAlert, true);
  assert.deepEqual(outage.alerts, []);
});

test("unexpected programming errors and invalid local cursor configuration fail despite a healthy source", async () => {
  await assert.rejects(scanSources(null, { fetchYar: async () => { throw new TypeError("program defect"); }, fetchBahamut: async () => ({ posts: [] }), allowAllFailed: true }), /program defect/);
  await assert.rejects(scanSources(null, { fetchYar: async () => [], maxPages: 0, allowAllFailed: true }), /BAHAMUT_MAX_PAGES/);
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
  await assert.rejects(main(), /All configured sources failed: YAR, Bahamut/);
  const {sourceHealth, ...history} = saved;
  assert.deepEqual(history, original);
  assert.deepEqual(Object.keys(sourceHealth), ["YAR", "Bahamut", "allSources"]);
  await main();
  assert.equal(messages.length, 0);
  recovered = true;
  await main();
  assert.equal(messages.length, 1);
  assert.match(messages[0], /NEW2026/);
  assert.doesNotMatch(messages[0], /KNOWN2026|OLD2026/);
  assert.ok(Object.values(saved.sourceHealth).every(item => item.lastAlertAt && !item.firstFailureAt));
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

test("Discord intake preview is read-only; production sends before committing its cursor", async (t) => {
  const channel = "1458839484668838073";
  const id = ((BigInt(Date.now()-1000) - 1420070400000n) << 22n).toString();
  installEnvironment(t, { YAR_SOURCE_MODE:"discord", YAR_DISCORD_CHANNEL_ID:channel,
    YAR_DISCORD_READER_TOKEN:"test_only_reader_token", BAHAMUT_SCAN_ENABLED:"false", DRY_RUN:"true" });
  let saved = structuredClone(previous);
  const writes = [];
  let failWebhook = false;
  t.mock.method(globalThis,"fetch",async (url,options={}) => {
    const parsed=new URL(url);
    if(parsed.hostname==="api.github.com" && !options.method) {
      return Response.json([{...issue,body:'<!-- wwm-code-state:start -->\n```json\n'+JSON.stringify(saved)+'\n```\n<!-- wwm-code-state:end -->'}]);
    }
    if(parsed.hostname==="discord.com" && parsed.pathname === "/api/v10/channels/"+channel) return Response.json({id:channel,type:0,guild_id:"1"});
    if(parsed.hostname==="discord.com" && parsed.pathname.endsWith("/messages")) {
      return Response.json([{id,channel_id:channel,author:{id:YAR_BOT_ID,bot:true},content:"`NEW2026`\n`KNOWN2026`",embeds:[]}]);
    }
    if(parsed.hostname==="discord.com" && options.method==="POST"){
      writes.push("webhook");
      assert.match(JSON.parse(options.body).content,/NEW2026/);
      assert.doesNotMatch(JSON.parse(options.body).content,/KNOWN2026/);
      assert.ok(JSON.parse(options.body).content.endsWith("[YAR 兌換碼清單]("+YAR_PUBLIC_URL+")"));
      return new Response(null,{status:failWebhook?503:204});
    }
    if(parsed.hostname==="api.github.com" && options.method==="PATCH"){
      writes.push("state");
      saved=JSON.parse(JSON.parse(options.body).body.match(/```json\s*([\s\S]*?)\s*```/)[1]);
      return Response.json({number:1});
    }
    assert.fail("unexpected network request: "+url);
  });
  await main();
  assert.deepEqual(writes,[]);
  process.env.DRY_RUN="false";
  failWebhook=true;
  await assert.rejects(main(),/All Discord webhooks failed/);
  assert.equal(saved.yarDiscord,undefined);
  assert.deepEqual(writes,["webhook"]);
  writes.length=0;
  failWebhook=false;
  await main();
  assert.equal(saved.yarDiscord.lastMessageId,id);
  assert.deepEqual(writes,["webhook","state"]);
  writes.length=0;
  await main();
  assert.deepEqual(writes,["state"]);
});

test("production Discord intake continues during intermittent Bahamut 403 without repeated annotations or codes", async (t) => {
  const channel = "1458839484668838073";
  const id = ((BigInt(Date.now()-1000) - 1420070400000n) << 22n).toString();
  installEnvironment(t, { YAR_SOURCE_MODE: "discord", YAR_DISCORD_CHANNEL_ID: channel,
    YAR_DISCORD_READER_TOKEN: "test_only_reader_token" });
  let saved = { ...structuredClone(previous), expiredCodes: ["OLD2026"], seenCodes: ["KNOWN2026", "OLD2026"] };
  let blocked = true;
  let stateWriteFails = false;
  const messages = [];
  const annotations = [];
  t.mock.method(console, "warn", (message) => { if (String(message).startsWith("::warning::")) annotations.push(message); });
  t.mock.method(globalThis, "fetch", async (url, options={}) => {
    const parsed = new URL(url);
    if (parsed.hostname === "api.github.com" && !options.method) return Response.json([{...issue, body: encodeState(saved)}]);
    if (parsed.hostname === "api.github.com" && options.method === "PATCH") {
      if (stateWriteFails) return new Response("unavailable", { status: 503 });
      saved = JSON.parse(JSON.parse(options.body).body.match(/```json\s*([\s\S]*?)\s*```/)[1]);
      return Response.json({ number: 1 });
    }
    if (parsed.hostname === "forum.gamer.com.tw") return blocked ? new Response("blocked", { status: 403 }) :
      new Response('<section data-sn="10363"><a data-floor="363"></a><article><div class="c-article__content">謝謝</div></article></section>');
    if (parsed.pathname === "/api/v10/channels/" + channel) return Response.json({ id: channel, type: 0, guild_id: "1" });
    if (parsed.pathname.endsWith("/messages")) return Response.json([{ id, channel_id: channel, author: { id: YAR_BOT_ID, bot: true }, content: "`NEW2026`\n`KNOWN2026`\n`OLD2026`", embeds: [] }]);
    if (parsed.hostname === "discord.com" && options.method === "POST") { messages.push(JSON.parse(options.body).content); return new Response(null, { status: 204 }); }
    assert.fail("Unexpected request");
  });
  await main();
  assert.equal(saved.yarDiscord.lastMessageId, id);
  assert.deepEqual(saved.bahamut, previous.bahamut);
  assert.equal(messages.length, 1);
  assert.match(messages[0], /NEW2026/);
  assert.doesNotMatch(messages[0], /KNOWN2026|OLD2026/);
  assert.equal(annotations.length, 1);
  blocked = false;
  await main();
  assert.equal(saved.sourceHealth.Bahamut.firstFailureAt, undefined);
  blocked = true;
  await main();
  assert.equal(annotations.length, 1);
  assert.equal(messages.length, 1);
  assert.deepEqual(saved.expiredCodes, ["OLD2026"]);
  // A real persistence fault is fatal even within the source cooldown.
  stateWriteFails = true;
  await assert.rejects(main(), /GitHub API returned HTTP 503/);
});

