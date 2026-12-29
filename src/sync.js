import {
  YAR_PUBLIC_URL,
  fetchYarSnapshot,
  normalizeCode,
  isFatalSourceError,
} from "./monitor.js";
import { fetchBahamutReplies } from "./bahamut.js";
import { fetchYarDiscord } from "./yar-discord.js";
import { reconcileAutomaticState, reconcileManualState } from "./combined-state.js";
import { appendFile } from "node:fs/promises";
import { pathToFileURL } from "node:url";

const STATE_TITLE = "[WWM Monitor] State - do not edit";
const STATE_START = "<!-- wwm-code-state:start -->";
const STATE_END = "<!-- wwm-code-state:end -->";
const MAX_STATE_BYTES = 60_000;
const MAX_MESSAGE_CONTENT = 2000;
const SUPPRESS_EMBEDS = 1 << 2;
const ANNOUNCEMENT_SOURCE_URL = YAR_PUBLIC_URL;
const SOURCE_ALERT_INTERVAL_MS = 6 * 60 * 60 * 1000;

function requireEnvironment(name) {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`Missing environment variable: ${name}`);
  return value;
}

function validateRepository(value) {
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(value)) {
    throw new Error("GitHub repository format is invalid");
  }
  return value.split("/").map(encodeURIComponent).join("/");
}

function validateWebhookUrl(value) {
  const url = new URL(value);
  const parts = url.pathname.split("/").filter(Boolean);
  if (
    url.protocol !== "https:" ||
    url.hostname !== "discord.com" ||
    url.search ||
    url.hash ||
    parts.length !== 4 ||
    parts[0] !== "api" ||
    parts[1] !== "webhooks" ||
    !/^\d+$/.test(parts[2]) ||
    !/^[A-Za-z0-9._-]{20,}$/.test(parts[3])
  ) {
    throw new Error("DISCORD_WEBHOOK_URL format is invalid");
  }
  return url.toString();
}

function parseWebhookUrls() {
  const raw =
    process.env.DISCORD_WEBHOOK_URLS?.trim() ||
    process.env.DISCORD_WEBHOOK_URL?.trim();

  if (!raw) {
    throw new Error(
      "Missing environment variable: DISCORD_WEBHOOK_URLS or DISCORD_WEBHOOK_URL",
    );
  }

  const urls = raw
    .split(/\r?\n/)
    .map((value) => value.trim())
    .filter(Boolean)
    .map(validateWebhookUrl);

  return [...new Set(urls)];
}

function parseManualEntries(value) {
  const tokens = value?.match(/[A-Za-z0-9][A-Za-z0-9_-]{5,31}/g) ?? [];
  const entries = new Map();

  for (const token of tokens) {
    entries.set(normalizeCode(token), {
      code: token.trim(),
      status: "active",
    });
  }

  return [...entries.values()];
}

async function githubRequest(repository, token, path, options = {}) {
  const response = await fetch(
    `https://api.github.com/repos/${repository}${path}`,
    {
      ...options,
      headers: {
        accept: "application/vnd.github+json",
        authorization: `Bearer ${token}`,
        "content-type": "application/json",
        "user-agent": "wwm-code-monitor",
        "x-github-api-version": "2022-11-28",
        ...options.headers,
      },
      signal: AbortSignal.timeout(15_000),
    },
  );

  if (!response.ok) {
    throw new Error(`GitHub API returned HTTP ${response.status}`);
  }
  if (response.status === 204) return null;
  return response.json();
}

export function encodeState(state) {
  // Preserve history without pruning when JSON indentation approaches the Issue limit.
  const pretty = JSON.stringify(state, null, 2);
  const json = Buffer.byteLength(pretty, "utf8") > 50_000 ? JSON.stringify(state) : pretty;
  const body = `${STATE_START}\n\`\`\`json\n${json}\n\`\`\`\n${STATE_END}`;
  if (Buffer.byteLength(body, "utf8") > MAX_STATE_BYTES) {
    throw new Error("State data is too large for the GitHub Issue");
  }
  return body;
}

function decodeState(body) {
  const start = body.indexOf(STATE_START);
  const end = body.indexOf(STATE_END);
  if (start < 0 || end <= start) {
    throw new Error("GitHub state issue format is invalid");
  }

  const section = body.slice(start + STATE_START.length, end);
  const match = section.match(/```json\s*([\s\S]*?)\s*```/);
  if (!match) throw new Error("GitHub state JSON block was not found");
  return JSON.parse(match[1]);
}

async function loadStateIssue(repository, token) {
  const issues = await githubRequest(
    repository,
    token,
    "/issues?state=open&per_page=100",
  );

  const matches = issues
    .filter(
      (item) =>
        !item.pull_request &&
        item.title?.trim() === STATE_TITLE,
    )
    .sort((a, b) => (b.number ?? 0) - (a.number ?? 0));

  console.log(
    `Found ${matches.length} state issue(s): ${
      matches.map((item) => `#${item.number}`).join(", ") || "none"
    }`,
  );

  const issue = matches[0];

  if (!issue) {
    return { issue: null, state: null };
  }

  return {
    issue,
    state: decodeState(issue.body ?? ""),
  };
}

async function saveState(repository, token, issue, state) {
  const body = JSON.stringify({ title: STATE_TITLE, body: encodeState(state) });
  if (issue) {
    return githubRequest(repository, token, `/issues/${issue.number}`, {
      method: "PATCH",
      body,
    });
  }
  return githubRequest(repository, token, "/issues", {
    method: "POST",
    body,
  });
}

async function postDiscord(webhookUrl, payload) {
  const response = await fetch(webhookUrl, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      allowed_mentions: { parse: [] },
      flags: SUPPRESS_EMBEDS,
      ...payload,
    }),
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) {
    throw new Error(`Discord Webhook returned HTTP ${response.status}`);
  }
}

async function postDiscordAll(webhookUrls, payload) {
  const results = await Promise.allSettled(
    webhookUrls.map((webhookUrl) =>
      postDiscord(webhookUrl, payload),
    ),
  );

  let successCount = 0;
  let failureCount = 0;

  results.forEach((result, index) => {
    if (result.status === "fulfilled") {
      successCount += 1;
    } else {
      failureCount += 1;
      console.warn(
        `Discord webhook ${index + 1} failed: ${result.reason?.message ?? result.reason}`,
      );
    }
  });

  console.log(
    `Discord broadcast complete: ${successCount} succeeded, ${failureCount} failed.`,
  );

  if (successCount === 0) {
    throw new Error("All Discord webhooks failed.");
  }
}

function chunkCodeLines(entries, maxLength) {
  const chunks = [];
  let current = [];
  let currentLength = 0;

  for (const entry of entries) {
    const line = `\`${entry.code}\``;
    if (line.length > maxLength) {
      throw new Error("Discord message has no room for a complete code");
    }
    const nextLength = currentLength + (current.length > 0 ? 1 : 0) + line.length;
    if (current.length > 0 && nextLength > maxLength) {
      chunks.push(current);
      current = [];
      currentLength = 0;
    }
    currentLength += (current.length > 0 ? 1 : 0) + line.length;
    current.push(line);
  }

  if (current.length > 0) chunks.push(current);
  return chunks;
}

export function buildCodeMessages(title, entries, source = {}) {
  const sourceUrl = source.url ?? ANNOUNCEMENT_SOURCE_URL;
  const sourceLabel = source.source === "bahamut"
    ? `巴哈姆特第 ${source.floor} 樓`
    : "YAR 兌換碼清單";
  const prefix = `**${title}**\n\n`;
  const suffix = `\n\n[${sourceLabel}](${sourceUrl})`;
  const maxCodeLength = MAX_MESSAGE_CONTENT - prefix.length - suffix.length;
  return chunkCodeLines(entries, maxCodeLength).map((lines) => ({
    content: `${prefix}${lines.join("\n")}${suffix}`,
  }));
}

async function postCodeMessages(webhookUrls, title, entries, source) {
  for (const payload of buildCodeMessages(title, entries, source)) {
    await postDiscordAll(webhookUrls, payload);
  }
}

function isSourceScanEnabled() {
  return process.env.SOURCE_SCAN_ENABLED !== "false";
}

export async function scanSources(previousState, {
  fetchYar = () => fetchYarSnapshot(fetch, { previousUpdatedAt: previousState?.yar?.sourceUpdatedAt }),
  fetchBahamut = fetchBahamutReplies,
  fetchDiscord = fetchYarDiscord,
  yarMode = process.env.YAR_SOURCE_MODE || "web",
  bahamutEnabled = process.env.BAHAMUT_SCAN_ENABLED !== "false",
  maxPages = Number(process.env.BAHAMUT_MAX_PAGES || 8),
  allowAllFailed = false,
} = {}) {
  if (!["web", "discord", "hybrid"].includes(yarMode)) throw new Error("Invalid YAR_SOURCE_MODE");
  const sources = [
    ...(yarMode !== "discord" ? [{ name: "YAR", key: "yarEntries", run: () => fetchYar() }] : []),
    ...(yarMode !== "web" ? [{ name: "YAR Discord", key: "yarDiscord", run: () => fetchDiscord(previousState?.yarDiscord) }] : []),
    ...(bahamutEnabled ? [{
      name: "Bahamut", key: "bahamut",
      run: () => fetchBahamut(previousState?.bahamut, { maxPages }),
    }] : []),
  ];
  const output = { yarEntries: null, yarMetadata: null, yarDiscord: null, bahamut: null, failures: [], warnings: [], attempted: sources.map((source) => source.name) };
  const results = await Promise.allSettled(sources.map((source) => source.run()));
  for (const [index, result] of results.entries()) {
    const source = sources[index];
    if (result.status === "fulfilled") {
      if (source.key === "yarEntries" && !Array.isArray(result.value)) {
        const { entries, updatedAt, source: endpoint, url, activeCount, expiredCount, warnings } = result.value;
        output.yarEntries = entries;
        output.yarMetadata = { sourceUpdatedAt: updatedAt, endpoint, url, activeCount, expiredCount };
        output.warnings.push(...warnings.map((warning) => `YAR: ${warning}`));
        console.log(`YAR source loaded: ${endpoint} (${url}); updated ${updatedAt}; ${activeCount} active, ${expiredCount} expired.`);
      } else {
        output[source.key] = result.value;
        console.log(`${source.name} source loaded.`);
      }
    } else {
      if (isFatalSourceError(result.reason)) throw result.reason;
      const message = `${source.name}: ${result.reason?.message ?? "source read failed"}`;
      output.failures.push(message);
      console.warn(`Source failed: ${message}`);
    }
  }
  for (const warning of [...output.failures, ...output.warnings]) {
    // Always log details. Annotations are emitted by main after applying the
    // persisted notification cooldown, not once per fetch or endpoint.
    console.warn(warning.replace(/[\r\n]/g, " "));
  }
  if (!allowAllFailed && !output.yarEntries && !output.yarDiscord && !output.bahamut) {
    throw new Error(`All configured sources failed; state unchanged. ${output.failures.join(" | ")}`);
  }
  return output;
}

// Persist bounded health metadata in the same state Issue. A successful read
// closes the incident, but must not erase its six-hour notification cooldown.
// A total outage has an independent clock so a recent partial outage cannot
// suppress escalation on the first complete loss of coverage.
export function updateSourceHealth(previousHealth, snapshot, now) {
  const health = { ...previousHealth };
  const alerts = [];
  const recovered = [];
  const at = Date.parse(now);
  const allFailed = snapshot.attempted.length > 0 && snapshot.attempted.every(name =>
    snapshot.failures.some(message => message.startsWith(`${name}:`)));
  const update = (name, failure) => {
    const prior = health[name];
    const alertedAt = Date.parse(prior?.lastAlertAt);
    const onCooldown = Number.isFinite(alertedAt) && at >= alertedAt && at - alertedAt < SOURCE_ALERT_INTERVAL_MS;
    if (!failure) {
      if (prior?.firstFailureAt) recovered.push(name);
      if (onCooldown) health[name] = { lastAlertAt: prior.lastAlertAt };
      else delete health[name];
      return false;
    }
    health[name] = {
      firstFailureAt: prior?.firstFailureAt ?? now,
      lastAlertAt: onCooldown ? prior.lastAlertAt : now,
    };
    return !onCooldown;
  };
  for (const name of snapshot.attempted) {
    const degraded = [...snapshot.failures, ...(snapshot.warnings ?? [])].some(message => message.startsWith(`${name}:`));
    if (update(name, degraded)) alerts.push(name);
  }
  const totalAlert = update("allSources", allFailed);
  return { health, alerts, recovered, totalAlert, allFailed };
}

async function writeScanSummary(snapshot, result, dryRun, healthStatus) {
  const count = result.announcements.reduce((total, item) => total + item.entries.length, 0);
  const newBaseline = `${dryRun ? "預計" : "本次"}建立，既有內容不公告`;
  const lines = [
    `## 兌換碼掃描${dryRun ? "（預覽，不發送、不寫入）" : ""}`,
    "",
    `- 掃描狀態：${healthStatus}`,
    `- YAR：${snapshot.yarEntries ? `讀取成功，${snapshot.yarEntries.filter((item) => item.status === "active").length} 組可用碼` : snapshot.attempted.includes("YAR") ? "讀取失敗，保留原紀錄" : "網頁／API 已停用，保留原紀錄"}`,
    ...(snapshot.yarMetadata ? [
      `- YAR 來源：${snapshot.yarMetadata.endpoint} — ${snapshot.yarMetadata.url}`,
      `- YAR 資料更新時間（UTC）：${snapshot.yarMetadata.sourceUpdatedAt}`,
      `- YAR 已失效碼：${snapshot.yarMetadata.expiredCount} 組`,
    ] : []),
    `- YAR Discord：${snapshot.yarDiscord ? `讀取成功，${snapshot.yarDiscord.pagesRead} 頁，${snapshot.yarDiscord.batches.length} 則來源訊息（空頻道不代表已驗證實際推播）` : snapshot.attempted.includes("YAR Discord") ? "讀取失敗，保留游標" : "未啟用"}`,
    ...(snapshot.yarDiscord && dryRun ? [
      `- YAR Discord 辨識結果（僅兌換碼）：${snapshot.yarDiscord.batches.flatMap(batch => batch.entries.map(entry => entry.code)).join(", ") || "無新訊息或可用碼"}`,
    ] : []),
    `- 巴哈：${snapshot.bahamut ? `讀取成功，${snapshot.bahamut.pagesRead} 頁，最新第 ${snapshot.bahamut.lastFloor} 樓` : "未讀取成功或已停用，保留原進度"}`,
    `- 本次${dryRun ? "預計" : "待"}通知：${count} 組`,
    `- YAR 基準：${result.yarFirstRun ? newBaseline : "未變更"}`,
    `- 巴哈基準：${result.bahamutFirstRun ? newBaseline : "未變更"}`,
    ...[...snapshot.failures, ...snapshot.warnings].map((message) => `- 注意：${message.replace(/[\r\n]/g, " ")}`),
    "",
  ];
  console.log(lines.join("\n"));
  if (process.env.GITHUB_STEP_SUMMARY) await appendFile(process.env.GITHUB_STEP_SUMMARY, lines.join("\n"));
}

export async function main() {
  const repository = validateRepository(requireEnvironment("GH_REPOSITORY"));
  const githubToken = requireEnvironment("GH_STATE_TOKEN");
  const dryRun = process.env.DRY_RUN === "true";
  const webhookUrls = dryRun ? null : parseWebhookUrls();
  const now = new Date().toISOString();
  const manualEntries = parseManualEntries(process.env.MANUAL_CODES);

  if (manualEntries.length > 0) {
    const stored = await loadStateIssue(repository, githubToken);
    const result = reconcileManualState(
      stored.state ?? { initialized: false, codes: [] },
      manualEntries,
      now,
    );

    encodeState(result.state); // Validate size before any external announcement.
    if (!dryRun && result.newActive.length > 0) {
      await postCodeMessages(webhookUrls, "玩家回報新兌換碼", result.newActive);
    }
    if (!dryRun) await saveState(repository, githubToken, stored.issue, result.state);

    console.log(
      `${dryRun ? "Preview: " : ""}Manual report checked ${manualEntries.length} code(s), found ${result.newActive.length} new.`,
    );
    return;
  }

  if (!isSourceScanEnabled()) {
    console.log(
      "Source scanning is disabled. Manual /report submissions still work.",
    );
    return;
  }

  const stored = await loadStateIssue(repository, githubToken);
  const snapshot = await scanSources(stored.state, { allowAllFailed: true });
  const allFailed = !snapshot.yarEntries && !snapshot.yarDiscord && !snapshot.bahamut;
  // Never initialize or advance cursors on a total outage. Keep every
  // pre-existing code, source timestamp and deduplication record intact.
  const result = allFailed
    ? { state: { ...(stored.state ?? { initialized: false, codes: [] }) }, announcements: [] }
    : reconcileAutomaticState(stored.state, snapshot, now);
  const { health, alerts, recovered, totalAlert } = updateSourceHealth(stored.state?.sourceHealth, snapshot, now);
  result.state.sourceHealth = health;
  const healthStatus = snapshot.failures.length
    ? allFailed
      ? `全部來源失敗（重大異常，未推進紀錄）；${totalAlert ? "首次／6 小時重大提醒" : "通知冷卻中，仍未恢復"}`
      : `部分完成（可用來源正常處理）；${alerts.length ? "首次／6 小時警示：" + alerts.join(", ") : "異常通知冷卻中"}`
    : snapshot.warnings.length ? `備援來源正常（端點異常）；${alerts.length ? "首次／6 小時警示：" + alerts.join(", ") : "異常通知冷卻中"}` : "正常";
  encodeState(result.state);
  await writeScanSummary(snapshot, result, dryRun, healthStatus);
  if (recovered.length) console.log(`Source recovered: ${recovered.map(name => name === "allSources" ? "overall coverage" : name).join(", ")}.`);
  for (const name of alerts) {
    const details = [...snapshot.failures, ...snapshot.warnings].filter(message => message.startsWith(`${name}:`)).join(" | ");
    console.warn(`::warning::${details.replace(/[\r\n]/g, " ")}`);
  }

  if (dryRun) {
    if (snapshot.attempted.includes("YAR Discord") && !snapshot.yarDiscord) throw new Error("YAR Discord unavailable; preview incomplete.");
    if (!snapshot.yarDiscord && !snapshot.yarEntries) throw new Error("YAR unavailable or stale; preview incomplete.");
    return;
  }

  if (!allFailed && !stored.state?.initialized) {
    const title = "兌換碼監控已建立";
    const description = `已建立 ${result.state.codes.length} 組兌換碼基準資料。之後只會通知新出現的兌換碼。`;
    await postDiscordAll(webhookUrls, {
      content: `**${title}**\n${description}\n[YAR 兌換碼清單](${ANNOUNCEMENT_SOURCE_URL})`,
    });
  }
  for (const announcement of result.announcements) {
    await postCodeMessages(webhookUrls, "發現新兌換碼", announcement.entries, announcement);
    console.log(`Announced ${announcement.source}: ${announcement.entries.map((entry) => entry.code).join(", ")}`);
  }
  // Keep the previous cursor/seen history if Discord fails, so a later scan retries.
  await saveState(repository, githubToken, stored.issue, result.state);
  console.log("Source sync complete; state saved.");
  // A partial result is successful, not a failed job. Only total coverage
  // loss triggers the throttled GitHub failure notification; every repeat
  // remains explicitly degraded in the summary. State/Discord/program errors
  // above are never suppressed by this cooldown.
  if (totalAlert) {
    throw new Error(`All configured sources failed: ${snapshot.attempted.join(", ")}; state history and cursors unchanged.`);
  }

}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
}

