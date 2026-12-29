import test from "node:test";
import assert from "node:assert/strict";
import {
  parseArlenPage,
  parseBahamutThread,
  parsePcGamerArticle,
  parseYarCodesPayload,
  validateYarSnapshot,
  fetchYarSnapshot,
  parseYarPublicPage,
  reconcileSourceState,
  reconcileState,
  YAR_URL, YAR_PUBLIC_URL, fetchSourceText,
} from "../src/monitor.js";

test("parses active and struck-through codes from the first post", () => {
  const html = `
    <section>
      <a data-floor="1">first floor</a>
      <article>
        <div class="c-article__content">
          <div>ACTIVE2026</div>
          <strike>EXPIRED2026</strike>
          <strike>WWMGLtiktok</strike>
        </div>
      </article>
    </section>
    <section>
      <a data-floor="2">reply</a>
      <article>
        <div class="c-article__content">REPLY2026</div>
      </article>
    </section>
  `;

  assert.deepEqual(parseBahamutThread(html), [
    { code: "ACTIVE2026", status: "active" },
    { code: "EXPIRED2026", status: "expired" },
    { code: "WWMGLTIKTOK", status: "expired" },
  ]);
});

test("parses active and expired codes from Arlen", () => {
  const html = `
    <main>
      <h2>有效兌換碼 2 個</h2>
      <button>MX8MYAYJ4Q 有效 複製</button>
      <button>jxt3ctjhwp 有效 複製</button>
      <h2>失效兌換碼 1 個</h2>
      <button>AMTRC8F3AJ 失效 複製</button>
    </main>
  `;

  assert.deepEqual(parseArlenPage(html), [
    { code: "MX8MYAYJ4Q", status: "active" },
    { code: "JXT3CTJHWP", status: "active" },
    { code: "AMTRC8F3AJ", status: "expired" },
  ]);
});

test("parses active and expired codes from PC Gamer", () => {
  const html = `
    <article>
      <header>
        <span>PC Gamer THE GLOBAL AUTHORITY ON PC GAMES</span>
        <a>Find out about our magazine</a>
      </header>
      <table>
        <tr><th>Code</th><th>Reward</th></tr>
      </table>
      <h2>All active Where Winds Meet Codes</h2>
      <p>Here are all the active codes currently available for Where Winds Meet:</p>
      <table>
        <tr><th>Code</th><th>Reward</th></tr>
        <tr><td>MEETINHM</td><td>150x Echo Jade</td></tr>
        <tr><td>hd4crchptn</td><td>3x Echo Jade</td></tr>
      </table>
      <h3>Expired Where Winds Meet Codes</h3>
      <ul>
        <li>WWMDEVTALK - expired reward</li>
      </ul>
    </article>
  `;

  assert.deepEqual(parsePcGamerArticle(html), [
    { code: "MEETINHM", status: "active" },
    { code: "HD4CRCHPTN", status: "active" },
    { code: "WWMDEVTALK", status: "expired" },
  ]);
});

test("parses Yar active and expired lists without treating used codes as expired", () => {
  assert.deepEqual(
    parseYarCodesPayload({
      active: [
        { code: "TF37WR876K", addedAt: "2026-09-17T00:00:00Z" },
        { code: "yryqhtneda" },
        { code: "TF37WR876K" },
      ],
      expired: [{ code: "AMTRC8F3AJ" }],
    }),
    [
      { code: "TF37WR876K", status: "active" },
      { code: "YRYQHTNEDA", status: "active" },
      { code: "AMTRC8F3AJ", status: "expired" },
    ],
  );
});

test("rejects missing or malformed Yar lists before updating state", () => {
  assert.throws(() => parseYarCodesPayload({ active: [], expired: [] }));
  assert.throws(() => parseYarCodesPayload({ active: [{ code: "GOOD123" }] }));
  assert.throws(() =>
    parseYarCodesPayload({ active: [{ code: "BAD CODE" }], expired: [] }),
  );
});

test("first Yar scan baselines old codes; later scans announce only new codes", () => {
  const first = reconcileSourceState(
    {
      initialized: true,
      sourceUrl: "https://www.arlenfuture.com/games/where-winds-meet-codes/",
      codes: [
        {
          code: "KNOWN2026",
          status: "active",
          firstSeenAt: "2026-09-16T00:00:00.000Z",
          lastSeenAt: "2026-09-16T00:00:00.000Z",
        },
        {
          code: "OLD2026",
          status: "active",
          firstSeenAt: "2026-09-16T00:00:00.000Z",
          lastSeenAt: "2026-09-16T00:00:00.000Z",
        },
      ],
    },
    [
      { code: "KNOWN2026", status: "active" },
      { code: "BASELINE2026", status: "active" },
      { code: "OLD2026", status: "expired" },
    ],
    "2026-09-17T00:00:00.000Z",
    YAR_URL,
  );

  assert.equal(first.firstRun, true);
  assert.deepEqual(first.newActive, []);
  assert.equal(first.state.scannedSourceUrl, YAR_URL);
  assert.deepEqual(
    first.state.codes.map((entry) => entry.code),
    ["BASELINE2026", "KNOWN2026"],
  );

  const second = reconcileSourceState(
    first.state,
    [
      { code: "KNOWN2026", status: "active" },
      { code: "BASELINE2026", status: "active" },
      { code: "NEWCODE2026", status: "active" },
    ],
    "2026-09-17T06:00:00.000Z",
    YAR_URL,
  );
  assert.equal(second.firstRun, false);
  assert.deepEqual(second.newActive, [
    { code: "NEWCODE2026", status: "active" },
  ]);
});

test("manual reports before the first Yar scan do not bypass the baseline", () => {
  const result = reconcileSourceState(
    {
      initialized: true,
      sourceUrl: YAR_URL,
      scannedSourceUrl: null,
      codes: [],
    },
    [{ code: "EXISTING2026", status: "active" }],
    "2026-09-17T00:00:00.000Z",
    YAR_URL,
  );

  assert.equal(result.firstRun, true);
  assert.deepEqual(result.newActive, []);
});

test("first run creates a baseline without announcing old active codes", () => {
  const result = reconcileState(
    { initialized: false, codes: [] },
    [
      { code: "ACTIVE2026", status: "active" },
      { code: "EXPIRED2026", status: "expired" },
    ],
    "2026-06-19T00:00:00.000Z",
  );

  assert.equal(result.firstRun, true);
  assert.deepEqual(result.newActive, []);
  assert.deepEqual(result.state.codes, [
    {
      code: "ACTIVE2026",
      status: "active",
      firstSeenAt: "2026-06-19T00:00:00.000Z",
      lastSeenAt: "2026-06-19T00:00:00.000Z",
    },
  ]);
});

test("later runs announce only unseen active codes", () => {
  const result = reconcileState(
    {
      initialized: true,
      codes: [
        {
          code: "KNOWN2026",
          status: "active",
          firstSeenAt: "2026-06-18T00:00:00.000Z",
          lastSeenAt: "2026-06-18T00:00:00.000Z",
        },
      ],
    },
    [
      { code: "KNOWN2026", status: "active" },
      { code: "NEWCODE2026", status: "active" },
      { code: "OLD2026", status: "expired" },
    ],
    "2026-06-19T00:00:00.000Z",
  );

  assert.deepEqual(result.newActive, [
    { code: "NEWCODE2026", status: "active" },
  ]);
});

test("expired source codes are removed from stored state", () => {
  const result = reconcileState(
    {
      initialized: true,
      codes: [
        {
          code: "KNOWN2026",
          status: "active",
          firstSeenAt: "2026-06-18T00:00:00.000Z",
          lastSeenAt: "2026-06-18T00:00:00.000Z",
        },
        {
          code: "OLD2026",
          status: "active",
          firstSeenAt: "2026-06-18T00:00:00.000Z",
          lastSeenAt: "2026-06-18T00:00:00.000Z",
        },
      ],
    },
    [
      { code: "KNOWN2026", status: "active" },
      { code: "OLD2026", status: "expired" },
    ],
    "2026-06-19T00:00:00.000Z",
  );

  assert.deepEqual(
    result.state.codes.map((entry) => entry.code),
    ["KNOWN2026"],
  );
});

const now = Date.parse("2026-12-17T05:30:00Z");
const latest = "2026-12-16T21:59:27.663Z";
const old = "2026-11-03T18:08:48.265Z";
const stalePayload = { updatedAt: old, active: [{ code: "OBSOLETE2026" }], expired: [{ code: "JIANGNAN25" }] };
const currentPayload = {
  updatedAt: latest, active: ["DQYCJCKJED", "JIANGNAN25", "ESWAQTKQXF"].map((code) => ({ code })),
  expired: [{ code: "OBSOLETE2026" }],
};
const feed = "https://codes-feed.yar.gg/codes.json";
const primary = "https://wwmcodes.com/api/codes";
const legacy = "https://codes.yar.gg/api/codes";
const html = (payload) => `<script>
    let codeEntries = ${JSON.stringify(payload.active)};
    let archivedExpiredCodeEntries = ${JSON.stringify(payload.expired)};
    let appliedCodesUpdatedAt = ${JSON.stringify(payload.updatedAt)};
    let serverCodesStatus = ${JSON.stringify({ maintenance: payload.maintenance })};
  </script>`;

test("rejects stale, regressed, missing, future and maintenance snapshots", () => {
  assert.throws(() => validateYarSnapshot(stalePayload, { now }), /stale/);
  assert.throws(() => validateYarSnapshot(currentPayload, { now, previousUpdatedAt: "2026-12-17T00:00:00Z" }), /regressed/);
  assert.throws(() => validateYarSnapshot({ ...currentPayload, updatedAt: null }, { now }), /timestamp/);
  assert.throws(() => validateYarSnapshot({ ...currentPayload, updatedAt: "2026-12-18T00:00:00Z" }, { now }), /future/);
  assert.throws(() => validateYarSnapshot({ ...currentPayload, maintenance: { active: true } }, { now }), /maintenance/);
});

test("the same source timestamp is valid while within the freshness limit, not confused with no new codes", () => {
  assert.equal(validateYarSnapshot(currentPayload, { now, previousUpdatedAt: latest }).updatedAt, latest);
});

test("public JSON feed is the primary source and does not probe obsolete endpoints", async () => {
  const urls = [];
  const result = await fetchYarSnapshot(async (url) => {
    urls.push(String(url));
    return Response.json(currentPayload);
  }, { now });
  assert.deepEqual(urls, [feed]);
  assert.equal(result.source, "public JSON feed");
  assert.equal(result.updatedAt, latest);
  assert.equal(result.activeCount, 3);
  assert.deepEqual(result.entries.filter((item) => item.status === "active").map((item) => item.code),
    ["DQYCJCKJED", "JIANGNAN25", "ESWAQTKQXF"]);
  assert.deepEqual(result.warnings, []);
});

test("stale feed falls back to newest validated API rather than resetting baseline", async () => {
  const urls = [];
  const result = await fetchYarSnapshot(async (url) => {
    urls.push(String(url));
    return Response.json(String(url) === feed ? stalePayload : String(url) === legacy
      ? { ...currentPayload, updatedAt: "2026-12-15T00:00:00Z" } : currentPayload);
  }, { now });
  assert.deepEqual(urls, [feed, primary, legacy]);
  assert.equal(result.source, "public API");
  assert.match(result.warnings[0], /stale/);
  assert.match(result.warnings[1], /older data/);
});

test("uses new public page when feed and APIs fail, then legacy page if needed", async () => {
  const result = await fetchYarSnapshot(async (url) => String(url) === YAR_PUBLIC_URL
    ? new Response(html(currentPayload)) : new Response("unavailable", { status: 403 }), { now });
  assert.equal(result.source, "public page");
  assert.equal(result.activeCount, 3);
  assert.equal(result.warnings.length, 3);
  const last = await fetchYarSnapshot(async (url) => String(url) === YAR_URL
    ? new Response(html(currentPayload)) : new Response("unavailable", { status: 404 }), { now });
  assert.equal(last.source, "legacy public page");
  assert.deepEqual(parseYarPublicPage(html(currentPayload)), { ...currentPayload, maintenance: undefined });
  assert.throws(() => parseYarPublicPage(html(currentPayload).replace("let codeEntries", "let renamedCodes")));
});

test("rejects JSON-shaped stale replies from every source", async () => {
  await assert.rejects(fetchYarSnapshot(async (url) => [YAR_URL, YAR_PUBLIC_URL].includes(String(url))
    ? new Response(html(stalePayload)) : Response.json(stalePayload), { now }), /stale/);
});

test("same timestamp disagreement in fallback APIs must be resolved by public page data", async () => {
  let pageRead = false;
  const mock = (payload) => async (url) => {
    if (String(url) === feed) return new Response("blocked", { status: 403 });
    if ([YAR_URL, YAR_PUBLIC_URL].includes(String(url))) {
      pageRead = true;
      return new Response(html(payload));
    }
    return Response.json(String(url) === primary ? currentPayload :
      { ...currentPayload, active: [{ code: "DIFFERENT2026" }] });
  };
  const result = await fetchYarSnapshot(mock(currentPayload), { now });
  assert.equal(pageRead, true);
  assert.equal(result.source, "public page");
  await assert.rejects(fetchYarSnapshot(mock(stalePayload), { now }), /disagree/);
});

test("retries transport, incomplete body and transient HTTP but not permanent errors", async () => {
  const source = { name: "test", url: feed, host: new URL(feed).hostname, retryDelayMs: 0 };
  let calls = 0;
  const text = await fetchSourceText(source, async () => {
    calls++;
    if (calls === 1) throw new TypeError("network");
    if (calls === 2) return new Response("short", { headers: { "content-length": "30" } });
    return new Response("complete");
  });
  assert.equal(text, "complete");
  assert.equal(calls, 3);
  calls = 0;
  await assert.rejects(fetchSourceText(source, async () => {
    calls++;
    return new Response("blocked", { status: 403 });
  }), /403/);
  assert.equal(calls, 1);
  calls = 0;
  assert.equal(await fetchSourceText(source, async () => ++calls === 1
    ? new Response("busy", { status: 503 }) : new Response("ok")), "ok");
  assert.equal(calls, 2);
  calls = 0;
  await assert.rejects(fetchSourceText(source, async () => {
    calls++; return new Response("slow down", { status: 429, headers: { "retry-after": "60" } });
  }), /429/);
  assert.equal(calls, 1);
});
