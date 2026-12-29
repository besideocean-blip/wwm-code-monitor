import { looksLikeCode, normalizeCode, SourceConfigurationError } from "./monitor.js";

// Verified from the invite on https://codes.yar.gg/discord.
export const YAR_BOT_ID = "1554057185409892372";
const API = "https://discord.com/api/v10";
const ID = /^\d{17,20}$/;
const MAX_PAGES = 10;
const MAX_INITIAL_AGE_MS = 24 * 60 * 60 * 1000;
const DELAY = (ms) => new Promise(resolve => setTimeout(resolve, ms));
const tokenPattern = "[A-Za-z0-9][A-Za-z0-9_-]{5,31}";
const labels = /^(?:new\s+)?(?:redeem(?:ption)?|exchange|gift|coupon)?\s*codes?\s*$|^(?:新(?:增)?|最新|有效)?(?:兌換碼|兑换码|禮包碼|礼包码|序號)$/i;

function isNewer(a, b) { return BigInt(a) > BigInt(b); }
function snowflakeAt(ms) { return ((BigInt(Math.floor(ms)) - 1420070400000n) << 22n).toString(); }
function safeCode(text) {
  return typeof text === "string" && looksLikeCode(text) && !/^(?:REDEEMCODE|GIFTCODe|EXCHANGECODE|DISCORD|WHEREWINDSMEET|NEWCODES|NEWCODE|EXPIRES|UNLIMITED|UNVERIFIED|PERMANENT|NODATE|UNKNOWN|ACTIVE|EXPIRED|LIMITED)$/i.test(text);
}

// Deliberately conservative: never mine arbitrary chat or URLs for tokens.
// The only accepted messages are authored by the verified WWM Codes bot.
export function parseYarDiscordMessage(message, now = Date.now()) {
  if (message?.author?.id !== YAR_BOT_ID || message.author.bot !== true || message.webhook_id) return null;
  if (typeof message.content !== "string" || !Array.isArray(message.embeds)) {
    throw new Error("YAR Discord message content unavailable; check Message Content intent");
  }
  const texts = [{ text: message.content, codeField: false }];
  for (const embed of message.embeds) {
    if (typeof embed.description === "string") texts.push({ text: embed.description, codeField: false });
    for (const field of embed.fields ?? []) {
      if (typeof field.value === "string") texts.push({ text: field.value, codeField: labels.test(String(field.name).trim()) });
      // Some embeds use the code as a field name with the expiry in its value.
      if (typeof field.name === "string" && /^\x60[A-Za-z0-9_-]+\x60$/.test(field.name.trim())) {
        texts.push({ text: field.name + " " + String(field.value ?? ""), codeField: true });
      }
    }
  }
  const codes = new Map();
  let recognised = false;
  for (const { text, codeField } of texts) {
    // Strip URLs, mentions and struck-out codes before looking for tokens.
    const clean = text.replace(/https?:\/\/[^\s<>)]+/gi, "").replace(/<@!?&?\d+>/g, "").replace(/~~[^~\n]+~~/g, "");
    for (let line of clean.split(/\r?\n/)) {
      const explicit = [];
      const expired = /\bexpired\b|已失效|已過期|已过期/i.test(line) ||
        [...line.matchAll(/<t:(\d{9,12})(?::[A-Za-z])?>/g)].some(m => Number(m[1]) * 1000 <= now);
      for (const match of line.matchAll(new RegExp("\\x60(" + tokenPattern + ")\\x60", "g"))) explicit.push(match[1]);
      for (const match of line.matchAll(new RegExp("\\*\\*(" + tokenPattern + ")\\*\\*", "g"))) explicit.push(match[1]);
      // A label, a whole code-only line, or a code-only embed field is accepted.
      const plain = line.replace(/<t:\d+(?::[A-Za-z])?>/g, "").replace(/\*\*|\x60/g, "").replace(/^\s*[-•]\s*/, "").trim();
      const labelled = plain.match(/^(?:code|redeem code|exchange code|gift code|兌換碼|兑换码|禮包碼|礼包码)\s*[:：]\s*(.+)$/i)?.[1];
      const candidate = labelled ?? plain;
      if (new RegExp("^" + tokenPattern + "$").test(candidate) &&
          (Boolean(labelled) || codeField || /\d/.test(candidate) || /^WWM/i.test(candidate))) explicit.push(candidate);
      for (const code of explicit) {
        if (!safeCode(code)) continue;
        recognised = true;
        if (!expired) codes.set(normalizeCode(code), { code: normalizeCode(code), status: "unverified" });
      }
    }
  }
  if (!recognised) throw new Error("YAR Discord post format not recognized; cursor preserved for review");
  return [...codes.values()];
}

async function requestJson(path, token, fetchImpl, sleep) {
  for (let attempt = 0; attempt < 3; attempt++) {
    let res;
    try {
      res = await fetchImpl(API + path, {
        headers: { authorization: "Bot " + token, "user-agent": "DiscordBot (https://github.com/besideocean-blip/wwm-code-monitor, 2.1)" },
        redirect: "error",
        signal: AbortSignal.timeout(12_000),
      });
    } catch {
      if (attempt === 2) throw new Error("Discord API connection failed");
      await sleep(500 * 2 ** attempt);
      continue;
    }
    if (res.ok) {
      try { return await res.json(); } catch {
        if (attempt === 2) throw new Error("Discord API returned invalid JSON");
        await sleep(500 * 2 ** attempt);
        continue;
      }
    }
    if ((res.status === 429 || res.status >= 500) && attempt < 2) {
      const retryHeader = res.headers.get("retry-after");
      const retrySeconds = retryHeader == null ? NaN : Number(retryHeader);
      if (res.status === 429 && (!Number.isFinite(retrySeconds) || retrySeconds > 10)) {
        throw new Error("Discord API rate limited; retry next scan");
      }
      await sleep(res.status === 429 ? Math.max(500, retrySeconds * 1000) : 500 * 2 ** attempt);
      continue;
    }
    throw new Error("Discord API HTTP " + res.status);
  }
}

// Read only the one configured private intake channel; use before pagination so
// backlog cannot advance the cursor past an unread page. First connection looks
// back one day, then existing issue history suppresses already-published codes.
export async function fetchYarDiscord(previous, {
  channelId = process.env.YAR_DISCORD_CHANNEL_ID,
  token = process.env.YAR_DISCORD_READER_TOKEN,
  fetchImpl = fetch, sleep = DELAY, now = Date.now(), maxPages = MAX_PAGES,
} = {}) {
  channelId = channelId?.trim();
  token = token?.trim();
  if (!ID.test(channelId ?? "") || !token) throw new SourceConfigurationError("Missing or invalid YAR Discord channel ID / reader token");
  if (previous?.channelId && previous.channelId !== channelId) throw new SourceConfigurationError("YAR Discord channel changed; review migration before scanning");
  if (previous?.lastMessageId && !ID.test(previous.lastMessageId)) throw new SourceConfigurationError("YAR Discord cursor invalid");
  const channel = await requestJson("/channels/" + channelId, token, fetchImpl, sleep);
  if (channel?.id !== channelId || channel.type !== 0 || !channel.guild_id) {
    throw new SourceConfigurationError("YAR Discord intake must be a server text channel");
  }
  const lower = previous?.lastMessageId ?? snowflakeAt(now - MAX_INITIAL_AGE_MS);
  let before;
  let latest = lower;
  let pagesRead = 0;
  const batches = [];
  let finished = false;
  for (; pagesRead < maxPages;) {
    const response = await requestJson("/channels/" + channelId + "/messages?limit=100" + (before ? "&before=" + before : ""), token, fetchImpl, sleep);
    pagesRead++;
    if (!Array.isArray(response) || response.length > 100) throw new Error("Invalid Discord messages response");
    const messages = response.slice().sort((a, b) => {
      if (!ID.test(a?.id ?? "") || !ID.test(b?.id ?? "")) throw new Error("Invalid Discord message ID");
      return a.id === b.id ? 0 : isNewer(a.id, b.id) ? -1 : 1;
    });
    if (!messages.length) { finished = true; break; }
    for (const message of messages) {
      if (!ID.test(message?.id ?? "") || message.channel_id !== channelId || (before && !isNewer(before, message.id))) throw new Error("Invalid Discord message page");
      if (!isNewer(message.id, lower)) { finished = true; break; }
      if (isNewer(message.id, latest)) latest = message.id;
      const codes = parseYarDiscordMessage(message, now);
      if (codes !== null) batches.push({ id: message.id, entries: codes });
    }
    if (finished || messages.length < 100) { finished = true; break; }
    before = messages.at(-1).id;
  }
  if (!finished) throw new Error("YAR Discord backlog exceeds safe page limit; cursor preserved");
  batches.reverse();
  return { channelId, lastMessageId: latest, pagesRead, batches };
}

