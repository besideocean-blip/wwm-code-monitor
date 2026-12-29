// Watchdog has no state/Discord credentials. It only observes and dispatches
// the normal serialized scanner, never sends redemption codes itself.
import { pathToFileURL } from "node:url";

const SCAN = "sync-codes.yml";
const WATCHDOG = "redemption-watchdog.yml";
const GAP_MS = 20 * 60 * 1000;
const ACTIVE = new Set(["queued", "in_progress", "waiting", "pending", "requested"]);

export function shouldDispatchScan(runs, now = Date.now()) {
  const automatic = runs.filter((run) => run.head_branch === "main" &&
    (run.event !== "workflow_dispatch" || run.display_title === "WWM watchdog scan"));
  // A manual /report also holds the scanner lock, so leave it alone.
  if (runs.some((run) => run.head_branch === "main" && ACTIVE.has(run.status))) return false;
  return !automatic.some((run) => run.status === "completed" &&
    run.conclusion !== "cancelled" && run.conclusion !== "skipped" &&
    now - Date.parse(run.updated_at) < GAP_MS);
}

async function api(repository, token, path, payload) {
  const response = await fetch(`https://api.github.com/repos/${repository}/actions/workflows/${path}`, {
    method: payload ? "POST" : "GET",
    headers: { accept: "application/vnd.github+json", authorization: `Bearer ${token}`,
      "content-type": "application/json", "x-github-api-version": "2022-11-28" },
    ...(payload ? { body: JSON.stringify(payload) } : {}),
    signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error(`GitHub Actions HTTP ${response.status}`);
  return response.status === 204 ? null : response.json();
}

export async function main() {
  const repository = process.env.GH_REPOSITORY;
  const token = process.env.GH_TOKEN;
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repository ?? "") || !token) {
    throw new Error("Missing watchdog configuration");
  }
  const list = async (workflow) => (await api(repository, token, `${workflow}/runs?branch=main&per_page=100`)).workflow_runs;
  if (process.argv.includes("--heartbeat")) {
    const runs = await list(WATCHDOG);
    if (runs.some((run) => String(run.id) !== process.env.CURRENT_RUN_ID && ACTIVE.has(run.status))) {
      console.log("Another watchdog is queued or running; leaving heartbeat to it.");
      return;
    }
    await api(repository, token, `${WATCHDOG}/dispatches`, { ref: "main", inputs: { heartbeat: "true" } });
    console.log("Independent heartbeat dispatched.");
    return;
  }
  const runs = await list(SCAN);
  if (!shouldDispatchScan(runs)) {
    console.log("Recent scan or active work exists; no recovery needed.");
    return;
  }
  await api(repository, token, `${SCAN}/dispatches`, { ref: "main", inputs: { watchdog: "true", dry_run: "false" } });
  console.log("Missing automatic scan; recovery dispatched.");
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch((error) => { console.error(error.message); process.exitCode = 1; });
}
