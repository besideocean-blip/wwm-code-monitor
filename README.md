# Where Winds Meet Code Monitor

This project monitors Where Winds Meet redemption codes with GitHub Actions, a GitHub Issue, a Discord Webhook, and a Cloudflare Worker.

The automatic scanner supports [WWM Codes for Discord](https://codes.yar.gg/discord) as an opt-in replacement for direct YAR requests. By default it uses [codes.yar.gg](https://codes.yar.gg/) and the
[latest replies in the Bahamut code thread](https://forum.gamer.com.tw/C.php?bsn=75703&snA=388&last=1).
PC Gamer and Arlen remain disabled.

## Features

- Reads YAR's public active/expired lists and Bahamut's new reply floors on the existing 10-minute schedule (subject to GitHub delays).
- Compares codes with the state stored in a GitHub Issue.
- Keeps the existing plain-text Discord announcements, titles and one-code-per-line layout.
- Adds a source link and a reply-floor footer to Bahamut cards.
- Deduplicates codes across YAR, Bahamut and manual reports, including previously expired codes.
- Removes codes marked as confirmed expired by the site from the Issue state. A player's personal "used" marker does not mean a code is expired.
- Establishes a baseline on the first scan after switching sources, so the site's existing codes are not all announced at once.
- Accepts player reports through the Discord `/report` command. Reports use the same stored-code check before any announcement.
- Establishes an independent, quiet Bahamut baseline on its first successful scan.
- Follows older pages until it reaches the saved reply floor, so a page boundary does not skip new replies.
- Offers a `dry_run` preview that reads sources without posting to Discord or writing the Issue.

Both sources are community-maintained. A code listed as active has not necessarily
been verified with your game account. Bahamut candidates retain an internal `unverified` status;
they cannot expire codes from other sources. A failed source keeps its existing
state and does not stop the other source. If both sources fail, the run fails
without changing the state. The Actions summary shows each source's result.

## How It Works

Automatic scan:

```text
codes.yar.gg lists + Bahamut new reply floors
GitHub Actions
GitHub Issue state
Discord Webhook announcement
```

Player report:

```text
Discord /report
Cloudflare Worker
GitHub Actions manual_codes input
GitHub Issue comparison
Discord Webhook announcement
```

## GitHub Issue State

The workflow creates or updates an Issue titled:

```text
[WWM Monitor] State - do not edit
```

The Issue records current codes, a compact code history for deduplication, and the
last successfully scanned Bahamut floor. Existing state migrates automatically;
do not delete the Issue when upgrading or edit its JSON manually.

## Setup

In the repository's `Settings` -> `Environments`, create an environment named:

```text
discord-production
```

Add an environment secret named `DISCORD_WEBHOOK_URL` and set its value to your Discord channel's Webhook URL. Keep GitHub Actions and the `Scan WWM redemption codes` workflow enabled for scheduled scans and player reports.

## Add Codes Manually

In GitHub, open:

```text
Actions -> Scan WWM redemption codes -> Run workflow
```

Paste one or more codes into `manual_codes`, with one code per line if preferred. New codes are saved to the Issue and announced in Discord; known codes are not announced again.

## Discord `/report`

The Cloudflare Worker in `discord-report-worker/` handles the Discord `/report` command. Players enter suspected new codes in its `codes` field. The Worker starts the GitHub Actions workflow with the `manual_codes` input, and the workflow checks the Issue before posting to Discord.

See `discord-report-worker/README.md` for Worker setup.

## Schedule

The workflow is scheduled every 10 minutes, at minutes 7, 17, 27, 37, 47 and 57, with an independent watchdog:

```yaml
cron: "7,17,27,37,47,57 * * * *"
```

GitHub Actions interprets this schedule in UTC, which is eight hours behind Taiwan time.
Scheduled runs can be delayed; this is not an exact delivery-time guarantee.
`WWM redemption watchdog` is separately scheduled at minutes 3, 13, 23, 33, 43 and 53.
It only dispatches a recovery scan if main has no active scan and no completed
automatic attempt in the last 20 minutes. Its independent 20-minute heartbeat
also survives delayed cron without holding the scanner's concurrency lock.
Manual /report and automated scans keep the shared state lock; the watchdog
has no Discord or issue-write permissions.

## Preview and Source Status

Open `Actions -> Scan WWM redemption codes -> Run workflow`, leave `manual_codes`
empty and check `dry_run`. Inspect the run summary for separate YAR and Bahamut
results. Preview does not require a webhook and does not establish a saved baseline.
Run again with `dry_run` unchecked to save the first successful baseline.

Optional repository Actions variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `BAHAMUT_SCAN_ENABLED` | `true` | Set to `false` to keep YAR only. |
| `BAHAMUT_MAX_PAGES` | `8` | Catch-up page limit, from 1 to 12. A limit/fetch/parse failure leaves the cursor unchanged. |

## YAR freshness and recovery

The publisher is migrating to [wwmcodes.com](https://wwmcodes.com/). Its
frontend reads the [public JSON feed](https://codes-feed.yar.gg/codes.json)
first; the monitor now uses this feed first as well. If it fails validation or
cannot be read, the [new public API](https://wwmcodes.com/api/codes) and
[legacy public API](https://codes.yar.gg/api/codes) are compared. The new and
legacy websites' embedded JSON are further fallbacks; no third-party scripts
are executed. The retired Worker endpoint is no longer requested.
Transient HTTP/transport/incomplete-body failures get at most two retries with
backoff and bounded Retry-After. Permanent denials, malformed snapshots and
unsafe redirects immediately fall back rather than repeatedly retry.

The source's own update timestamp (not the fetch time) is verified. Missing,
future, regressed, maintenance and possibly stale (over seven days) snapshots are
rejected. An unchanged timestamp within seven days is allowed, because no new
codes may have been published. The last accepted timestamp is saved with the
existing Issue, only after successful notification. The legacy state identity
is preserved so migrating URLs cannot reset the baseline. The destination link
now points to the new site. Seen/expired history and the Bahamut cursor remain
intact; near-limit Issue JSON is compacted losslessly rather than pruned.

Every source failure is logged in the Actions summary and detailed log. If at
least one source works, verified scan progress and new-code delivery continue;
the run succeeds with a partial-completion summary instead of a failure email.
Each degraded source (including fallback endpoint warnings) gets a warning
annotation at most once every six hours, even when it briefly recovers. The
first total outage and six-hour total-outage reminders fail the job independently
of the per-source cooldown. Repeated total outages have an explicit critical
summary but do not repeat failure emails during that window. If all sources
fail, no cursor, timestamp or known code is advanced; only health metadata is
saved. Discord delivery (all destinations failed), state write, local config
and unexpected programming errors still fail normally without suppression.
The health-only metadata uses the same existing state Issue; no new notification
destination, secret, or changes to code history are required.
Direct web mode needs no new secrets.

## YAR Discord intake (opt-in)

Use the official fan-project bot invite on https://codes.yar.gg/discord. Create a
dedicated private server text channel, separated from your public webhook
destinations. Configure `/wwm-setup` in **new message per batch** mode, preferably
English, and leave the mention role unset. Do not enable the continuously edited
24-hour message mode: the receiver uses new-message IDs.

A separate Discord bot that you control reads this channel through Discord's
official REST API. It needs only View Channel and Read Message History on the
intake channel (not Administrator, Send Messages or access to general chat).
Enable Message Content Intent in its Developer Portal if required. Do not use
a personal Discord user token or the WWM Codes bot's token.

In GitHub Settings -> Environments -> discord-production:

- Add environment secret `YAR_DISCORD_READER_TOKEN` (your dedicated reader bot token).
- Add variable `YAR_DISCORD_CHANNEL_ID` (the private text channel ID).
- **Do not switch the production mode yet.** Manually run Scan WWM redemption codes
  with `dry_run=true` and `yar_discord_preview=true`. This checks the Discord
  source without sending webhooks, writing the Issue or making YAR web requests.
  Confirm an actual WWM Codes post was parsed; an empty channel alone is not proof
  of end-to-end function.
- After verifying a real post, add variable `YAR_SOURCE_MODE=discord` to replace
  the blocked site/API requests. `web` is the default; `hybrid` explicitly enables
  both YAR transports. Bahamut remains independent.

Only WWM Codes messages from its invite-verified bot ID are parsed. Relay batches
are incremental, not a complete active/expired snapshot, so they cannot expire
or reset existing entries. On the first connection, read at most the last 24
hours, deduplicate against the entire existing Issue history, and never announce
the initial baseline of a new installation. Later scans resume the saved message
ID, with bounded pagination and retries; unknown formats and incomplete backlogs
fail without advancing the cursor. The public source link remains YAR, not the
private channel. No new messages is a healthy connection, not evidence that
the upstream bot is delivering all codes. A missed/deleted source post cannot be
recovered through Discord history; Bahamut remains the backup.

The code parser has synthetic fixture tests; real post layout and actual Discord
permissions must be verified before production activation. If reverting, set
`YAR_SOURCE_MODE=web`; do not delete the existing state Issue.

## Bahamut Scope and Limitations

- Scans reply floors with text content, not the first-floor summary, small B1/B2
  comments, images, or later edits to already-processed floors.
- Reads multiple codes from one reply, including line breaks, spaces, commas and
  slashes. Groups unseen codes into one card and splits oversized cards as needed.
- Removes quoted passages, links and crossed-out codes. It skips expired-code lines
  and uses conservative token heuristics. Ten-letter codes are also accepted in
  multi-code lists; other letter-only codes need a code label or preceding list
  heading. These rules can still miss codes; YAR remains the structured backup.
- Uses the existing project's `data-floor` and `c-article__content` selectors.
  Synthetic fixture tests do not prove that the live site's layout is unchanged.
- The live check on 2026-09-28 (Taiwan time) read YAR successfully but received
  HTTP 403 from Bahamut. This version does not bypass access checks. Its Bahamut
  connection and current HTML layout still need verification in your Actions runner.
- State is saved after notifications succeed so a Discord failure can be retried.
  If Discord accepts a message but its response or the subsequent state write fails,
  a retry may duplicate it. Exactly-once delivery is not guaranteed.

## Tests

```sh
node --test
```

No new npm dependencies are required. Discord intake requires its own reader secret. Tests use mocked network requests
and do not send real Discord messages.

## Security

Never commit a Discord Webhook URL, Discord Bot Token, GitHub Token, `.env` file, API key, or other secret. Store secrets in GitHub Secrets or Cloudflare Worker Secrets. Rotate any token or Webhook URL that has been exposed.

## License

MIT License

