const SOURCE_URL = "https://forum.gamer.com.tw/C.php?bsn=75703&snA=388";
const SOURCE_HOST = "forum.gamer.com.tw";
const ARLEN_URL = "https://www.arlenfuture.com/games/where-winds-meet-codes/";
const ARLEN_HOST = "www.arlenfuture.com";
const PC_GAMER_URL =
  "https://www.pcgamer.com/games/action/where-winds-meet-codes/";
const PC_GAMER_HOST = "www.pcgamer.com";
const YAR_URL = "https://codes.yar.gg/";
// YAR_URL is the permanent state identity: changing it would reset the baseline.
const YAR_PUBLIC_URL = "https://wwmcodes.com/";
const YAR_FEED_URL = "https://codes-feed.yar.gg/codes.json";
const YAR_API_URL = "https://wwmcodes.com/api/codes";
const YAR_LEGACY_API_URL = "https://codes.yar.gg/api/codes";
const YAR_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
const YAR_FUTURE_TOLERANCE_MS = 5 * 60 * 1000;
const MAX_SOURCE_BYTES = 2 * 1024 * 1024;
const MAX_REDIRECTS = 3;

// Explicit local configuration/state faults and unexpected programming errors
// must not be downgraded to a temporary external-source warning. Transport
// exceptions are already wrapped by the source HTTP clients; malformed remote
// JSON can legitimately throw SyntaxError and use a fallback.
export class SourceConfigurationError extends Error {}
export function isFatalSourceError(error) {
  return error instanceof SourceConfigurationError || error instanceof TypeError ||
    error instanceof ReferenceError || error instanceof RangeError;
}

const BLOCKED_TOKENS = new Set([
  "ACTIVE",
  "BUTTON",
  "COPY",
  "DISCORD",
  "EXPIRED",
  "FACEBOOK",
  "INSTAGRAM",
  "INVALID",
  "AUTHORITY",
  "MAGAZINE",
  "OFFICIAL",
  "REDEMPTION",
  "TWITTER",
  "VALID",
  "YOUTUBE",
]);

export function normalizeCode(value) {
  return value.trim().toUpperCase();
}

function decodeHtmlEntities(text) {
  const named = {
    amp: "&",
    apos: "'",
    gt: ">",
    lt: "<",
    nbsp: " ",
    quot: '"',
  };

  return text.replace(
    /&(#x[\da-f]+|#\d+|[a-z]+);/gi,
    (entity, value) => {
      if (value.startsWith("#x")) {
        return String.fromCodePoint(Number.parseInt(value.slice(2), 16));
      }
      if (value.startsWith("#")) {
        return String.fromCodePoint(Number.parseInt(value.slice(1), 10));
      }
      return named[value.toLowerCase()] ?? entity;
    },
  );
}

export function htmlToText(html) {
  return decodeHtmlEntities(
    html
      .replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1>/gi, " ")
      .replace(/<(br|\/div|\/p|\/li|\/h[1-6]|\/tr)\b[^>]*>/gi, "\n")
      .replace(/<[^>]+>/g, " "),
  )
    .replace(/\r/g, "")
    .replace(/[ \t]+/g, " ")
    .replace(/\n{2,}/g, "\n")
    .trim();
}

export function looksLikeCode(value) {
  const code = value.trim();
  if (!/^[A-Za-z0-9][A-Za-z0-9_-]{5,31}$/.test(code)) return false;

  const normalized = normalizeCode(code);
  if (BLOCKED_TOKENS.has(normalized)) return false;
  if (/\.(COM|NET|ORG|GG|IO)$/i.test(normalized)) return false;
  if (/^WWM[A-Za-z0-9_-]{3,28}$/i.test(code)) return true;

  const hasLetter = /[A-Za-z]/.test(code);
  const hasDigit = /\d/.test(code);
  const isUppercaseLettersOnly = /^[A-Z]{8,24}$/.test(code);
  return hasLetter && (hasDigit || isUppercaseLettersOnly);
}

function extractCodes(text) {
  const tokens = text?.match(/[A-Za-z0-9][A-Za-z0-9_-]{5,31}/g) ?? [];
  const codes = new Map();
  for (const token of tokens) {
    if (looksLikeCode(token)) codes.set(normalizeCode(token), token);
  }
  return [...codes.values()];
}

function setCodeEntry(entries, code, status) {
  const normalized = normalizeCode(code);
  const previous = entries.get(normalized);
  if (previous?.status === "expired") return;

  entries.set(normalized, {
    code: normalized,
    status,
  });
}

function separateExpiredMarkup(html) {
  const expiredChunks = [];
  let activeHtml = html.replace(
    /<(strike|s|del)\b[^>]*>([\s\S]*?)<\/\1>/gi,
    (_match, _tag, content) => {
      expiredChunks.push(content);
      return " ";
    },
  );

  activeHtml = activeHtml.replace(
    /<([a-z][\w:-]*)\b(?=[^>]*\bstyle=["'][^"']*text-decoration(?:-line)?\s*:[^"']*line-through)[^>]*>([\s\S]*?)<\/\1>/gi,
    (_match, _tag, content) => {
      expiredChunks.push(content);
      return " ";
    },
  );

  return { activeHtml, expiredHtml: expiredChunks.join("\n") };
}

export function parseBahamutThread(html) {
  const firstFloorIndex = html.search(/data-floor=["']1["']/i);
  if (firstFloorIndex < 0) {
    throw new Error("Bahamut first floor was not found");
  }

  const firstFloorHtml = html.slice(firstFloorIndex);
  const articleMatch = firstFloorHtml.match(
    /<div\s+class=["'][^"']*\bc-article__content\b[^"']*["'][^>]*>([\s\S]*?)<\/article>/i,
  );
  if (!articleMatch) {
    throw new Error("Bahamut first floor content was not found");
  }

  const { activeHtml, expiredHtml } = separateExpiredMarkup(articleMatch[1]);
  const entries = new Map();

  for (const code of extractCodes(htmlToText(activeHtml))) {
    setCodeEntry(entries, code, "active");
  }
  for (const code of extractCodes(htmlToText(expiredHtml))) {
    setCodeEntry(entries, code, "expired");
  }

  return [...entries.values()];
}

export function parsePcGamerArticle(html) {
  const text = htmlToText(html);
  const activeStart = text.search(
    /Here are all the active codes currently available for Where Winds Meet/i,
  );
  const expiredStart = text.search(/Expired Where Winds Meet Codes/i);

  if (activeStart < 0) {
    throw new Error("PC Gamer active code section was not found");
  }
  if (expiredStart <= activeStart) {
    throw new Error("PC Gamer expired code section was not found");
  }

  const entries = new Map();
  for (const code of extractCodes(text.slice(activeStart, expiredStart))) {
    setCodeEntry(entries, code, "active");
  }
  for (const code of extractCodes(text.slice(expiredStart))) {
    setCodeEntry(entries, code, "expired");
  }

  return [...entries.values()];
}

export function parseArlenPage(html) {
  const text = htmlToText(html);
  const activeStart = text.search(/有效兌換碼|有效碼/i);
  const expiredStart = text.search(/失效兌換碼|失效碼/i);
  const entries = new Map();

  if (activeStart >= 0) {
    const activeSection =
      expiredStart > activeStart
        ? text.slice(activeStart, expiredStart)
        : text.slice(activeStart);
    for (const code of extractCodes(activeSection)) {
      setCodeEntry(entries, code, "active");
    }
  }

  if (expiredStart >= 0) {
    for (const code of extractCodes(text.slice(expiredStart))) {
      setCodeEntry(entries, code, "expired");
    }
  }

  const statusPattern =
    /([A-Za-z0-9][A-Za-z0-9_-]{5,31})\s*(有效|失效|active|valid|expired|invalid)\b/gi;
  for (const match of text.matchAll(statusPattern)) {
    if (!looksLikeCode(match[1])) continue;
    const status = /失效|expired|invalid/i.test(match[2])
      ? "expired"
      : "active";
    setCodeEntry(entries, match[1], status);
  }

  if (entries.size === 0) {
    throw new Error("Arlen code sections were not found");
  }

  return [...entries.values()];
}

export function parseYarCodesPayload(payload) {
  if (
    !payload ||
    !Array.isArray(payload.active) ||
    !Array.isArray(payload.expired) ||
    payload.active.length === 0
  ) {
    throw new Error("Yar code lists are missing or empty");
  }

  const entries = new Map();
  for (const [status, items] of [
    ["active", payload.active],
    ["expired", payload.expired],
  ]) {
    for (const item of items) {
      const code = item?.code;
      if (
        typeof code !== "string" ||
        !/^[A-Za-z0-9][A-Za-z0-9_-]{5,31}$/.test(code)
      ) {
        throw new Error("Yar returned an invalid code entry");
      }
      setCodeEntry(entries, code, status);
    }
  }

  return [...entries.values()];
}

function validateUrl(value, expectedHost, label) {
  const url = new URL(value);
  if (url.protocol !== "https:" || url.hostname !== expectedHost) {
    throw new Error(`${label} source must use the official HTTPS host`);
  }
  return url;
}

// Retry only transient transport errors and HTTP statuses, not permanent
// access denials, unsafe redirects, malformed payloads or stale snapshots.
const RETRYABLE_HTTP = new Set([408, 425, 429, 500, 502, 503, 504]);
const RETRY_DELAY_MS = 750;
function transportError(source, error) {
  return Object.assign(new Error(`${source.name} transport failed (${error?.name ?? "Error"})`), { retryable: true });
}

async function fetchEntriesFromSource(source, fetchImpl = fetch) {
  for (let attempt = 0; ; attempt++) {
    try {
      return await fetchSourceOnce(source, fetchImpl);
    } catch (error) {
      if (!error.retryable || attempt >= 2) throw error;
      const delay = Math.max((source.retryDelayMs ?? RETRY_DELAY_MS) * 2 ** attempt, error.retryAfterMs ?? 0);
      if (delay > 10_000) throw error; // Don't ignore a long Retry-After; use another source.
      await new Promise((resolve) => setTimeout(resolve, delay));
    }
  }
}

async function fetchSourceOnce(source, fetchImpl) {
  let url = validateUrl(source.url, source.host, source.name);

  for (let redirects = 0; redirects <= MAX_REDIRECTS; redirects += 1) {
    let response;
    try { response = await fetchImpl(url, {
      redirect: "manual",
      headers: {
        "accept-language": source.language,
        "user-agent": "WWM-Code-Monitor/2.3",
        ...source.headers,
      },
      signal: AbortSignal.timeout(15_000),
    }); } catch (error) { throw transportError(source, error); }

    if (response.status >= 300 && response.status < 400) {
      const location = response.headers.get("location");
      if (!location || redirects === MAX_REDIRECTS) {
        throw new Error(`${source.name} source redirected too many times`);
      }
      const next = new URL(location, url);
      // Allow only the explicitly verified migration of the legacy public page.
      const allowedHost = source.redirectHost === next.hostname ? source.redirectHost : source.host;
      url = validateUrl(next, allowedHost, source.name);
      continue;
    }
    if (!response.ok) {
      const header = response.headers.get("retry-after");
      const retryAfterMs = header ? (/^\d+$/.test(header) ? Number(header) * 1000 : Math.max(0, Date.parse(header) - Date.now())) : 0;
      throw Object.assign(new Error(`${source.name} source returned HTTP ${response.status}`), {
        retryable: RETRYABLE_HTTP.has(response.status), retryAfterMs: Number.isFinite(retryAfterMs) ? retryAfterMs : 0,
      });
    }

    const declaredSize = Number(response.headers.get("content-length") || 0);
    if (declaredSize > MAX_SOURCE_BYTES) {
      throw new Error(`${source.name} source exceeded 2 MB`);
    }

    let buffer;
    try { buffer = await response.arrayBuffer(); } catch (error) { throw transportError(source, error); }
    if (declaredSize && !response.headers.get("content-encoding") && buffer.byteLength < declaredSize) {
      throw transportError(source, new Error("Incomplete response"));
    }
    if (buffer.byteLength > MAX_SOURCE_BYTES) {
      throw new Error(`${source.name} source exceeded 2 MB`);
    }

    return source.parse(new TextDecoder().decode(buffer));
  }

  throw new Error(`${source.name} source could not be loaded`);
}

export function fetchBahamutEntries() {
  return fetchEntriesFromSource({
    name: "Bahamut",
    url: SOURCE_URL,
    host: SOURCE_HOST,
    language: "zh-TW,zh;q=0.9",
    parse: parseBahamutThread,
  });
}

export function fetchArlenEntries() {
  return fetchEntriesFromSource({
    name: "Arlen",
    url: ARLEN_URL,
    host: ARLEN_HOST,
    language: "zh-TW,zh;q=0.9,en;q=0.8",
    parse: parseArlenPage,
  });
}

export function fetchSourceText(source, fetchImpl = fetch) {
  return fetchEntriesFromSource({ ...source, parse: (body) => body }, fetchImpl);
}

// The public page also contains the same structured lists in an inline script.
// Read only the three JSON literals, never execute third-party JavaScript.
export function parseYarPublicPage(html) {
  const literals = {};
  for (const name of ["codeEntries", "archivedExpiredCodeEntries", "appliedCodesUpdatedAt", "serverCodesStatus"]) {
    const pattern = new RegExp(`^\\s*let ${name}\\s*=\\s*(.+);\\s*$`, "m");
    const matches = [...html.matchAll(new RegExp(pattern.source, "gm"))];
    if (matches.length !== 1) throw new Error(`YAR public page is missing a unique ${name} literal`);
    literals[name] = JSON.parse(matches[0][1]);
  }
  return {
    active: literals.codeEntries,
    expired: literals.archivedExpiredCodeEntries,
    updatedAt: literals.appliedCodesUpdatedAt,
    maintenance: literals.serverCodesStatus?.maintenance,
  };
}

function yarTimestamp(value, label) {
  const parsed = typeof value === "string" && /^\d{4}-\d{2}-\d{2}T/.test(value)
    ? Date.parse(value) : NaN;
  if (!Number.isFinite(parsed)) throw new Error(`YAR ${label} timestamp missing or invalid`);
  return parsed;
}

export function validateYarSnapshot(payload, { now = Date.now(), previousUpdatedAt } = {}) {
  const updated = yarTimestamp(payload?.updatedAt, "source");
  const previous = previousUpdatedAt == null ? null : yarTimestamp(previousUpdatedAt, "saved source");
  if (updated > now + YAR_FUTURE_TOLERANCE_MS) throw new Error("YAR source timestamp is in the future");
  if (previous !== null && updated < previous) {
    throw new Error(`YAR source timestamp regressed: ${payload.updatedAt} < ${previousUpdatedAt}`);
  }
  if (now - updated > YAR_MAX_AGE_MS) {
    throw new Error(`YAR source may be stale: last updated ${payload.updatedAt} (over 7 days)`);
  }
  if (payload.maintenance?.active === true) throw new Error("YAR source is in maintenance");
  const entries = parseYarCodesPayload(payload);
  return {
    entries, updatedAt: new Date(updated).toISOString(),
    activeCount: entries.filter((item) => item.status === "active").length,
    expiredCount: entries.filter((item) => item.status === "expired").length,
  };
}

function fingerprint(snapshot) {
  return snapshot.entries.map(({ code, status }) => `${code}:${status}`).sort().join(",");
}

export async function fetchYarSnapshot(fetchImpl = fetch, options = {}) {
  const failures = [];
  const candidates = [
    { label: "public API", url: YAR_API_URL, parse: JSON.parse },
    { label: "legacy public API", url: YAR_LEGACY_API_URL, parse: JSON.parse },
  ];
  const read = async ({ label, url, parse, redirectHost }) => {
    const result = await fetchEntriesFromSource({
      name: `YAR ${label}`, url, host: new URL(url).hostname, redirectHost, retryDelayMs: options.retryDelayMs,
      language: "en-US,en;q=0.9",
      headers: { accept: parse === parseYarPublicPage ? "text/html" : "application/json", "cache-control": "no-cache" },
      parse: (body) => validateYarSnapshot(parse(body), options),
    }, fetchImpl);
    return { ...result, source: label, url };
  };
  // The new site's own frontend reads this published JSON first. Do not
  // repeatedly call obsolete or blocked API hosts when the feed is healthy.
  try {
    const feed = await read({ label: "public JSON feed", url: YAR_FEED_URL, parse: JSON.parse });
    return { ...feed, warnings: [] };
  } catch (error) {
    if (isFatalSourceError(error)) throw error;
    failures.push(`public JSON feed: ${error.message}`);
  }
  const results = await Promise.allSettled(candidates.map(read));
  const snapshots = [];
  for (const [index, result] of results.entries()) {
    if (result.status === "fulfilled") snapshots.push(result.value);
    else {
      if (isFatalSourceError(result.reason)) throw result.reason;
      failures.push(`${candidates[index].label}: ${result.reason?.message ?? "read failed"}`);
    }
  }
  snapshots.sort((a, b) => Date.parse(b.updatedAt) - Date.parse(a.updatedAt));
  let selected = snapshots[0];
  const conflict = snapshots.length === 2 && selected.updatedAt === snapshots[1].updatedAt &&
    fingerprint(selected) !== fingerprint(snapshots[1]);
  if (conflict) failures.push("YAR APIs disagree at the same update timestamp");
  if (!selected || conflict) {
    const pages = [
      { label: "public page", url: YAR_PUBLIC_URL, parse: parseYarPublicPage },
      { label: "legacy public page", url: YAR_URL, parse: parseYarPublicPage, redirectHost: new URL(YAR_PUBLIC_URL).hostname },
    ];
    let found = false;
    for (const candidate of pages) {
      try {
        const page = await read(candidate);
        if (conflict && (Date.parse(page.updatedAt) < Date.parse(selected.updatedAt) ||
            (page.updatedAt === selected.updatedAt && !snapshots.some((item) => fingerprint(item) === fingerprint(page))))) {
          throw new Error("public page does not resolve API disagreement");
        }
        selected = page;
        found = true;
        break;
      } catch (error) {
        if (isFatalSourceError(error)) throw error;
        failures.push(`${candidate.label}: ${error.message}`);
      }
    }
    if (!found) throw new Error(failures.join("; "));
  }
  for (const item of snapshots) {
    if (Date.parse(item.updatedAt) < Date.parse(selected.updatedAt)) {
      failures.push(`${item.source} returned older data (${item.updatedAt}); ignored`);
    }
  }
  return { ...selected, warnings: failures };
}

export async function fetchYarEntries(fetchImpl = fetch, options = {}) {
  return (await fetchYarSnapshot(fetchImpl, options)).entries;
}

export function fetchPcGamerEntries() {
  return fetchEntriesFromSource({
    name: "PC Gamer",
    url: PC_GAMER_URL,
    host: PC_GAMER_HOST,
    language: "en-US,en;q=0.9",
    parse: parsePcGamerArticle,
  });
}

export function reconcileState(
  previousState,
  currentEntries,
  now,
  sourceUrl = SOURCE_URL,
) {
  const initialized = previousState?.initialized === true;
  const known = new Map(
    (previousState?.codes ?? []).map((entry) => [
      normalizeCode(entry.code),
      entry,
    ]),
  );
  const newActive = [];

  for (const entry of currentEntries) {
    const normalized = normalizeCode(entry.code);
    const previous = known.get(normalized);

    if (entry.status === "expired") {
      known.delete(normalized);
      continue;
    }

    if (initialized && !previous && entry.status === "active") {
      newActive.push(entry);
    }

    known.set(normalized, {
      code: entry.code,
      status: entry.status,
      firstSeenAt: previous?.firstSeenAt ?? now,
      lastSeenAt: now,
    });
  }

  return {
    firstRun: !initialized,
    newActive,
    state: {
      initialized: true,
      sourceUrl,
      updatedAt: now,
      codes: [...known.values()].sort((a, b) =>
        a.code.localeCompare(b.code, "en", { sensitivity: "base" }),
      ),
    },
  };
}

export function reconcileSourceState(previousState, currentEntries, now, sourceUrl) {
  const previous = previousState ?? { initialized: false, codes: [] };
  const result = reconcileState(
    {
      ...previous,
      initialized:
        previous.initialized === true &&
        previous.scannedSourceUrl === sourceUrl,
    },
    currentEntries,
    now,
    sourceUrl,
  );

  return {
    ...result,
    state: { ...result.state, scannedSourceUrl: sourceUrl },
  };
}

export { ARLEN_URL, PC_GAMER_URL, SOURCE_URL, YAR_URL, YAR_PUBLIC_URL };

