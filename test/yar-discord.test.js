import test from "node:test";
import assert from "node:assert/strict";
import { fetchYarDiscord, parseYarDiscordMessage, YAR_BOT_ID } from "../src/yar-discord.js";
import { reconcileAutomaticState, reconcileManualState } from "../src/combined-state.js";
import { scanSources } from "../src/sync.js";
import { YAR_URL, YAR_PUBLIC_URL } from "../src/monitor.js";

const now = Date.parse("2026-12-29T12:00:00Z");
const channelId = "1458839484668838073";
const snowflake = seq => (((BigInt(now - 1000) - 1420070400000n) << 22n) + BigInt(seq)).toString();
const msg = (seq, content, extra={}) => ({
  id: snowflake(seq), channel_id: channelId, author: { id: YAR_BOT_ID, bot: true }, content, embeds: [], ...extra,
});
const opts = {
  channelId, token: "test-reader-token", now, sleep: async () => {},
};
function mockPages(pages) {
  let i = 0;
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push(url);
    assert.equal(options.headers.authorization, "Bot test-reader-token");
    assert.equal(options.redirect, "error");
    assert.ok(url.startsWith("https://discord.com/api/v10/channels/" + channelId));
    if (!url.includes("/messages?")) return Response.json({id: channelId, type: 0, guild_id: "1"});
    const payload = pages[i++];
    if (payload instanceof Response) return payload;
    if (payload === undefined) throw new Error("unexpected page");
    return Response.json(payload);
  };
  return {fetchImpl, calls};
}
test("only verified bot messages are accepted, links and unrelated numbers are ignored", () => {
  const entries = parseYarDiscordMessage(msg(1, "New codes!\n- `JIANGNAN25` — <t:1799000000:R>\n**SK6HFW6T3T**\nhttps://wwmcodes.com/NOTACODE42"), now);
  assert.deepEqual(entries.map(x => x.code), ["JIANGNAN25", "SK6HFW6T3T"]);
  assert.equal(parseYarDiscordMessage(msg(1, "`FAKECODE1`", {author:{id:"123", bot:true}})), null);
  assert.equal(parseYarDiscordMessage(msg(1, "`FAKECODE1`", {webhook_id:"123"})), null);
  assert.equal(parseYarDiscordMessage(msg(1, "`FAKECODE1`", {author:{id:YAR_BOT_ID, bot:false}})), null);
});
test("embed code field, expired timestamp, and missing content are handled", () => {
  const entries = parseYarDiscordMessage(msg(1, "", {embeds:[{
    fields:[{name:"Code", value:"ABCDEFGHIJ"}, {name:"Code", value:"`OLD2026` <t:1700000000:R>"}]
  }]}), now);
  assert.deepEqual(entries.map(x=>x.code), ["ABCDEFGHIJ"]);
  assert.throws(() => parseYarDiscordMessage(msg(2, "")), /format not recognized/);
  assert.throws(() => parseYarDiscordMessage(msg(3, undefined)), /content unavailable/);
});
test("reads backwards across pages then returns ordered batches; skips human messages and cursor", async () => {
  const items = Array.from({length:100}, (_, i) => msg(201-i, "human", {author:{id:"123",bot:false}}));
  items[0] = msg(201, "`NEWCODE2026`");
  const { fetchImpl, calls } = mockPages([items, [msg(101, "`ANOTHER2026`"), msg(100, "`KNOWN2026`")]]);
  const snapshot = await fetchYarDiscord({channelId,lastMessageId:snowflake(100)}, {...opts,fetchImpl});
  assert.equal(snapshot.lastMessageId, snowflake(201));
  assert.deepEqual(snapshot.batches.map(x=>x.entries[0].code), ["ANOTHER2026", "NEWCODE2026"]);
  assert.ok(calls.at(-1).endsWith("&before=" + snowflake(102)));
});
test("empty channel is a readable connection; 403, invalid format, and incomplete pagination fail closed", async () => {
  let mock = mockPages([[]]);
  const empty = await fetchYarDiscord(null, {...opts, fetchImpl:mock.fetchImpl});
  assert.equal(empty.batches.length, 0);
  mock = mockPages([new Response("", {status:403})]);
  await assert.rejects(fetchYarDiscord(null, {...opts, fetchImpl:mock.fetchImpl}), /HTTP 403/);
  assert.equal(mock.calls.length, 2);
  mock = mockPages([[msg(11, "")]]);
  await assert.rejects(fetchYarDiscord(null, {...opts, fetchImpl:mock.fetchImpl}), /format not recognized/);
  mock = mockPages([Array.from({length:100}, (_,i)=>msg(300-i, "no", {author:{id:"123",bot:false}}))]);
  await assert.rejects(fetchYarDiscord(null, {...opts, fetchImpl:mock.fetchImpl,maxPages:1}), /backlog/);
});
test("retry transient HTTP and respect long rate limit; channel changes require review", async () => {
  let mock = mockPages([new Response("",{status:503}),[msg(1,"`NEW2026`")]]);
  const result = await fetchYarDiscord(null,{...opts,fetchImpl:mock.fetchImpl});
  assert.equal(result.batches.length,1);
  mock = mockPages([new Response("",{status:429,headers:{"retry-after":"60"}})]);
  await assert.rejects(fetchYarDiscord(null,{...opts,fetchImpl:mock.fetchImpl}), /rate limited/);
  assert.equal(mock.calls.length,2);
  await assert.rejects(fetchYarDiscord({channelId:"123456789012345678"},{...opts,fetchImpl:mock.fetchImpl}), /channel changed/);
});
test("first activation reuses global history, preserves original YAR and Bahamut state, and never republishes expired or seen codes", () => {
  const previous = { initialized:true, scannedSourceUrl:YAR_URL, seenCodes:["KNOWN2026","OLD2026","MANUAL2026"], expiredCodes:["OLD2026"],
    codes:[{code:"KNOWN2026",status:"active"}], yar:{sourceUpdatedAt:"2026-12-28"}, bahamut:{initialized:true,lastFloor:649} };
  const yarDiscord = {channelId,lastMessageId:snowflake(10),pagesRead:1,batches:[{id:snowflake(10),entries:["KNOWN2026","OLD2026","MANUAL2026","NEW2026","new2026"].map(code=>({code}))}]};
  const snapshot = {yarDiscord, bahamut:{posts:[{floor:650,codes:["NEW2026","BAHA2026"],url:"https://example.test"}],lastFloor:650,pagesRead:1}};
  const result = reconcileAutomaticState(previous,snapshot,new Date(now).toISOString());
  assert.deepEqual(result.announcements.map(x=>[x.source,x.entries.map(e=>e.code)]), [["yar-discord",["NEW2026"]],["bahamut",["BAHA2026"]]]);
  assert.equal(result.announcements[0].url,YAR_PUBLIC_URL);
  assert.deepEqual(result.state.yar, previous.yar);
  assert.deepEqual(result.state.expiredCodes,previous.expiredCodes);
  assert.equal(result.state.bahamut.lastFloor,650);
  assert.equal(result.state.yarDiscord.lastMessageId,snowflake(10));
  assert.deepEqual(reconcileManualState(result.state,[{code:"new2026"}],new Date(now).toISOString()).newActive,[]);
  assert.deepEqual(reconcileAutomaticState(result.state,snapshot,new Date(now).toISOString()).announcements,[]);
  assert.deepEqual(reconcileAutomaticState(null,{yarDiscord},new Date(now).toISOString()).announcements,[]);
});
test("Discord mode makes no direct YAR web calls and Bahamut continues if Discord fails",async()=>{
  const snapshot=await scanSources(null,{yarMode:"discord",fetchYar:()=>assert.fail("web must be disabled"),
    fetchDiscord:async()=>{throw Error("HTTP 403");},fetchBahamut:async()=>({lastFloor:650})});
  assert.deepEqual(snapshot.attempted,["YAR Discord","Bahamut"]);
  assert.equal(snapshot.bahamut.lastFloor,650);
  assert.match(snapshot.failures[0], /YAR Discord: HTTP 403/);
});
