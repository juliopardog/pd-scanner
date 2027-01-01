import { get } from "../api.js";
import {
  CHANNEL, describeApi, describeBulk, describeNotify, empty, errorBox, fmtWhen, html, icon, mount,
  num, skeleton,
} from "../ui.js";
import { timeline, timelineEvents } from "./common.js";

const TABS = [["all", "Everything"], ["scans", "Scans"], ["alerts", "Alerts"], ["matches", "Matches"], ["people", "Decisions & bots"], ["audit", "Audit log"]];

/** Midnight (or end of day) of a YYYY-MM-DD date in Eastern time, as a Date. */
function etDate(ymd, endOfDay = false) {
  const guess = new Date(`${ymd}T${endOfDay ? "23:59:59" : "00:00:00"}Z`);
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York", hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit" }).formatToParts(guess).map((p) => [p.type, p.value]));
  const wall = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute, +parts.second);
  return new Date(guess.getTime() - (wall - guess.getTime()));
}
const ymdET = (d) => new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" }).format(d);

function runDetails(r) {
  const s = r.stats || {};
  const rows = [];
  if (r.job === "cycle") {
    if (s.ingest_bulk) rows.push(["SAM.gov daily file", describeBulk(s.ingest_bulk)]);
    if (s.ingest_api) rows.push(["Same-day API check", describeApi(s.ingest_api)]);
    if (s.score) for (const [p, c] of Object.entries(s.score)) {
      rows.push([`Scoring (${p})`, `${num(c.interested)} interested, ${num(c.maybe)} maybe, ${num(c.not_useful)} rescored as not useful, ${num(c.skipped)} unchanged`]);
    }
    if (s.notify) rows.push(["Alerts", describeNotify(s.notify)]);
    rows.push(["Started by", s.trigger === "cli" ? "manual run (command line)" : "scheduled worker"]);
    if (s.digest) rows.push(["Morning digest", "included in this scan"]);
  } else if (r.job === "ingest_bulk") {
    rows.push(["Result", s.reason ? "SAM.gov file unchanged since last check" : `${num(s.seen)} postings read, ${num(s.kept)} with your set-asides, ${num(s.new)} new, ${num(s.updated)} amended`]);
  } else if (r.job === "ingest_api") {
    rows.push(["Result", `${num(s.requests)} API call(s), ${num(s.new)} new, ${num(s.updated)} amended`]);
  } else if (r.job === "digest") {
    rows.push(["Result", r.status === "ok" ? "Digest email sent" : "Digest email failed"]);
  }
  rows.push(["Took", r.finished_at ? `${Math.max(1, Math.round((new Date(r.finished_at) - new Date(r.started_at)) / 1000))} s` : "—"]);
  return html`<dl class="kv" style="margin-top:10px">${rows.map(([k, v]) => html`<dt>${k}</dt><dd>${v}</dd>`)}</dl>
    ${s.error ? html`<div class="note" style="margin-top:10px"><strong class="danger">Error:</strong> ${s.error}</div>` : ""}
    ${s.traceback ? html`<details style="margin-top:8px"><summary class="small muted"><span class="chev">${icon("chev")}</span> Technical detail</summary><pre class="code">${s.traceback}</pre></details>` : ""}`;
}

const JOB = { cycle: "Scan", digest: "Morning digest", ingest_bulk: "SAM.gov file check", ingest_api: "Same-day SAM.gov check" };

function runRow(r) {
  const s = r.stats || {};
  const summary = r.job === "cycle"
    ? (r.status === "failed" ? `Failed: ${s.error || "unknown error"}` : [describeBulk(s.ingest_bulk), describeNotify(s.notify)].filter(Boolean).join(" · "))
    : "";
  return html`<details class="list-item" style="display:block">
    <summary class="row" style="flex-wrap:nowrap">
      <span class="chev">${icon("chev")}</span>
      <span class="badge ${r.status === "failed" || r.status === "rate_limited" ? "fail" : r.status === "ok" ? "okb" : ""}">${r.status}</span>
      <span class="grow" style="min-width:0"><span class="t" style="-webkit-line-clamp:1">${JOB[r.job] || r.job}${s.digest ? " + digest" : ""}</span>
        <span class="s" style="display:block">${summary}</span></span>
      <span class="label" style="white-space:nowrap">${fmtWhen(r.started_at)}</span>
    </summary>
    ${runDetails(r)}
  </details>`;
}

function matchList(title, items, note) {
  return html`<div class="section-head section"><h2>${title}</h2><span class="label">${items.length}</span></div>
    <div class="card flush list">${items.length ? items.map((o) => html`
      <a class="list-item" href="#/opp/${encodeURIComponent(o.notice_id)}"><div class="grow"><div class="t">${o.title}</div>
      <div class="s">${note(o)}</div></div><span class="label tabular">${o.score != null ? Math.round(o.score) : ""}</span></a>`)
      : html`<div style="padding:14px" class="small muted">None in this range.</div>`}</div>`;
}

/** One audit-log row: who asked for what, when, and whether it went through. Tap for the detail. */
function auditRow(r) {
  const ok = r.status < 400;
  const pretty = (v) => JSON.stringify(v, null, 2);
  return html`<details class="list-item" style="display:block">
    <summary style="display:flex;gap:10px;align-items:center;cursor:pointer">
      <span class="badge ${ok ? "okb" : "fail"}">${ok ? "done" : r.status === 403 ? "refused" : `failed ${r.status}`}</span>
      <div class="grow"><div class="t">${r.actor_name}${r.actor_kind === "bot" ? " (bot)" : ""} · ${r.event}</div>
        <div class="s">${r.notice_id ? html`<a href="#/opp/${encodeURIComponent(r.notice_id)}">${r.notice_id}</a> · ` : ""}${r.error || (r.response && r.response.answered_by ? `Answered by ${r.response.answered_by}`
          : r.response && r.response.approved_by ? `Approved by ${r.response.approved_by}` : "")}</div></div>
      <span class="label" style="white-space:nowrap">${fmtWhen(r.at)}</span>
    </summary>
    <div class="small muted" style="margin-top:6px">${r.method} ${r.path} · HTTP ${r.status}${r.source_ip ? ` · from ${r.source_ip}` : ""}</div>
    ${r.before != null ? html`<div class="label" style="margin-top:8px">Before</div><pre class="code">${pretty(r.before)}</pre>` : ""}
    ${r.request != null ? html`<div class="label" style="margin-top:8px">Sent</div><pre class="code">${pretty(r.request)}</pre>` : ""}
    ${r.response != null ? html`<div class="label" style="margin-top:8px">Result</div><pre class="code">${pretty(r.response)}</pre>` : ""}
  </details>`;
}

export async function render(el, { params, isCurrent }) {
  const tab = TABS.some(([k]) => k === params.tab) ? params.tab : "all";
  const today = ymdET(new Date());
  const from = params.from || ymdET(new Date(Date.now() - 6 * 864e5));
  const to = params.to || today;
  const failedOnly = params.failed === "1";
  const setParams = (p) => {
    const q = new URLSearchParams({ tab, from, to, ...(failedOnly ? { failed: "1" } : {}), ...p });
    if (q.get("failed") !== "1") q.delete("failed");
    location.hash = `#/activity?${q}`;
  };

  mount(el, html`
    <div class="page-head"><div><div class="label primary">04 / Activity</div><h1>Activity</h1></div>
      <form class="row" id="range" aria-label="Date range">
        <div class="field"><label class="label" for="from">From</label><input class="input" type="date" id="from" value="${from}" max="${today}"></div>
        <div class="field"><label class="label" for="to">To</label><input class="input" type="date" id="to" value="${to}" max="${today}"></div>
        <label class="switch" style="align-self:flex-end;padding-bottom:8px"><input type="checkbox" id="failed" ${failedOnly ? "checked" : ""}> Failures only</label>
      </form></div>
    <div class="tabs" role="tablist">${TABS.map(([k, t]) => html`<button role="tab" aria-selected="${k === tab}" data-tab="${k}">${t}</button>`)}</div>
    <div id="body">${skeleton(2)}</div>`);
  el.querySelector(".tabs").addEventListener("click", (e) => { const b = e.target.closest("[data-tab]"); if (b) setParams({ tab: b.dataset.tab }); });
  el.querySelector("#range").addEventListener("change", (e) => {
    if (e.target.id === "failed") setParams({ failed: e.target.checked ? "1" : "0" });
    else setParams({ from: el.querySelector("#from").value || from, to: el.querySelector("#to").value || to });
  });

  const since = etDate(from).toISOString(), until = etDate(to, true).toISOString();
  if (tab === "audit") {
    let log;
    try { log = await get("/audit-log", { since, until, limit: 1000, failed: failedOnly ? "true" : undefined }); }
    catch (err) { if (isCurrent()) mount(el.querySelector("#body"), errorBox(err)); return; }
    if (!isCurrent()) return;
    mount(el.querySelector("#body"), log.items.length ? html`
      <p class="small muted" style="margin-top:0">Every change anyone asked for, bots and you, newest first. Tap one for what was sent, what came back and what it replaced.</p>
      <div class="card flush list">${log.items.map(auditRow)}</div>`
      : empty(failedOnly ? "Nothing was refused in this range." : "No changes in this range.", "Reads aren't logged, only changes."));
    return;
  }
  let runs, notes, act;
  try {
    [runs, notes, act] = await Promise.all([
      get("/runs", { since, until, limit: 500 }),
      get("/notifications", { since, until, limit: 1000, status: failedOnly ? "failed" : undefined }),
      get("/activity", { since }),
    ]);
  } catch (err) { if (isCurrent()) mount(el.querySelector("#body"), errorBox(err)); return; }
  if (!isCurrent()) return;
  const inRange = (t) => t && t <= until;
  const runsShown = runs.filter((r) => !failedOnly || r.status === "failed" || r.status === "rate_limited");
  const body = el.querySelector("#body");

  if (tab === "scans") {
    const cycles = runsShown.filter((r) => r.job === "cycle").length;
    mount(body, runsShown.length ? html`
      <p class="small muted" style="margin-top:0">${num(cycles)} scans${failedOnly ? " failed" : ""} in this range. Tap one for details.</p>
      <div class="card flush list">${runsShown.map(runRow)}</div>`
      : empty(failedOnly ? "No failed scans in this range." : "No scans in this range.", failedOnly ? "Every scan finished normally." : "If the laptop was on, scans run every few hours."));
    return;
  }
  if (tab === "alerts") {
    mount(body, notes.length ? html`<div class="card flush list">${notes.map((n) => html`
      <a class="list-item" href="#/opp/${encodeURIComponent(n.notice_id)}">
        <span class="badge ${n.status === "failed" ? "fail" : "okb"}">${n.status}</span>
        <div class="grow"><div class="t">${n.title || n.notice_id}</div>
          <div class="s">${CHANNEL[n.channel] || n.channel} · ${n.kind === "updated" ? "amended notice" : "new notice"} v${n.notice_version}${n.detail ? ` · ${n.detail}` : ""}${n.status === "failed" ? " · retried next scan" : ""}</div></div>
        <span class="label" style="white-space:nowrap">${fmtWhen(n.at)}</span></a>`)}</div>`
      : empty(failedOnly ? "No failed alerts in this range." : "No alerts in this range.", "Bot alerts go out for scores of 55+, and a digest email each morning."));
    return;
  }
  const a = {
    runs: runsShown, notifications: { sent: failedOnly ? [] : notes.filter((n) => n.status !== "failed"), failed: notes.filter((n) => n.status === "failed") },
    feedback: failedOnly ? [] : act.feedback.filter((x) => inRange(x.created_at)),
    annotations: failedOnly ? [] : act.annotations.filter((x) => inRange(x.created_at)),
    proposals: failedOnly ? [] : act.proposals.filter((x) => inRange(x.created_at)),
  };
  if (tab === "matches") {
    mount(body, html`
      ${matchList("New matches", act.new_matches.filter((o) => inRange(o.backfill_promoted_at || o.first_seen_at)), (o) => `${o.bucket} · ${o.backfill_promoted_at ? "E-Rate backfill, shown since" : "first seen"} ${fmtWhen(o.backfill_promoted_at || o.first_seen_at)}`)}
      ${matchList("Amended", act.amended_matches.filter((o) => inRange(o.updated_at)), (o) => `${fmtWhen(o.updated_at)} · ${o.change_summary || "changed"}`)}
      ${matchList("Dropped off the list", act.dropped_matches.filter((o) => inRange(o.scored_at)), (o) => `${fmtWhen(o.scored_at)} · was ${o.prev_bucket}, now ${o.rejected_by ? o.rejected_by.replace(/_/g, " ") : "below 35"}`)}`);
    return;
  }
  if (tab === "people") { a.runs = []; a.notifications = { sent: [], failed: [] }; }
  const ev = timelineEvents(a, { includeIngest: tab === "all" && !a.runs.some((r) => r.job === "cycle") });
  mount(body, ev.length ? html`<div class="card">${timeline(ev.slice(0, 400))}</div>`
    : empty("Nothing in this range.", failedOnly ? "No failures — scans and alerts all went through." : "Try a wider date range."));
}
