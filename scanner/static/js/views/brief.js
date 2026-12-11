import { get, post } from "../api.js";
import {
  agency, ago, captureBadge, due, empty, errorBox, fmtWhen, greeting, html, labelBadge, mount, noteBody, noteLabel,
  num, plural, scoreRing, skeleton, todayLong, untilText,
} from "../ui.js";
import { bindQuickActions, pickCard, timeline, timelineEvents } from "./common.js";

const ALL_BUCKETS = ["interested", "maybe", "not_useful"];
const KEY_STATUS = {
  ok: "OK", invalid: "rejected by SAM.gov", throttled: "throttled", not_set: "not set", unknown: "not checked yet",
};

function watchLine(w) {
  if (!w) return "";
  const s = w.by_status || {};
  const parts = ["CHANGED", "CANCELLED", "UNKNOWN", "OK"].filter((k) => s[k]).map((k) => `${k} ${num(s[k])}`);
  return html`<div><span class="label">SAM amendment watch</span> ${w.last_daily_run_at ? `checked ${fmtWhen(w.last_daily_run_at)}` : "not run yet"}${parts.length ? ` · ${parts.join(" · ")}` : ""}</div>`;
}

/** Site visits / pre-bids inside the alert window (Gap 4), mandatory first. */
function siteVisitLines(items) {
  if (!items || !items.length) return "";
  return html`<div><span class="label">Site visits</span></div>
    ${items.slice(0, 6).map((a) => html`<div class="${a.tier === "mandatory" ? "warn" : "muted"}">
      ${a.tier === "mandatory" ? "MANDATORY" : "optional"} ${a.visit_date}${a.time ? " " + a.time : ""}
      (${a.business_days_until === 0 ? "today" : `${a.business_days_until} business day(s)`}) ·
      <a href="#/opp/${encodeURIComponent(a.notice_id)}">${a.title || a.notice_id}</a></div>`)}`;
}

/** Scan coverage (Gap 6): SAM key, calls used, the SAM file, UNKNOWN amendments, tallies. */
function scanHealth(sys) {
  const k = sys.sam_key;
  if (!k) return "";
  const csv = sys.csv;
  const t = sys.tallies || {};
  const keyless = Object.values(sys.keyless_calls?.today || {}).reduce((n, v) => n + (v.calls || 0), 0);
  const lanes = Object.entries(t.kept_by_lane || {}).map(([l, n]) => `${l === "none" ? "no lane" : l} ${num(n)}`).join(" · ");
  const out = Object.entries(t.screened_out || {}).filter(([, n]) => n).map(([r, n]) => `${r} ${num(n)}`).join(" · ");
  const until = k.blocked_until ? ` until ${fmtWhen(k.blocked_until)}` : "";
  return html`
    <div class="section-head section"><h2>Scan coverage</h2><a class="small" href="#/settings">Settings →</a></div>
    <div class="card stack small">
      ${(sys.scan_warnings || []).map((w) => html`<div class="warn"><strong>${w}</strong></div>`)}
      <div><span class="label">SAM API key</span> ${KEY_STATUS[k.status] || k.status}${k.status === "invalid" || k.status === "throttled" ? until : ""}
        · ${num(k.calls_used_today)}/${num(k.allowance)} keyed calls today (key cap ${num(k.cap)}) · ${num(keyless)} keyless</div>
      <div><span class="label">SAM file</span> ${csv ? html`${fmtWhen(csv.date)} · ${(csv.size_bytes / 1e6).toFixed(0)} MB · newest posting ${fmtWhen(csv.newest_posted_at)}` : "not pulled yet"}</div>
      ${watchLine(sys.watch)}
      ${siteVisitLines(sys.site_visits)}
      <div><span class="label">Kept by lane</span> ${lanes || "—"}</div>
      <div class="muted"><span class="label">Screened out</span> ${out || "—"}${t.no_deadline ? ` · ${num(t.no_deadline)} kept with no deadline` : ""}</div>
    </div>`;
}

function summarySentence(s) {
  const parts = [];
  parts.push(s.cycles ? `${plural(s.cycles, "scan")} ran${s.cycles_failed ? ` (${s.cycles_failed} failed)` : ""}` : "no scans ran");
  if (s.new_interested) parts.push(`${s.new_interested} new strong match${s.new_interested > 1 ? "es" : ""}`);
  if (s.new_maybe) parts.push(`${s.new_maybe} new possible match${s.new_maybe > 1 ? "es" : ""}`);
  if (!s.new_interested && !s.new_maybe) parts.push("no new matches");
  if (s.amended) parts.push(plural(s.amended, "amendment"));
  if (s.dropped) parts.push(`${s.dropped} dropped off the list`);
  const sent = [];
  if (s.emails_sent) sent.push(plural(s.emails_sent, "email"));
  if (s.webhooks_sent) sent.push(plural(s.webhooks_sent, "bot alert"));
  parts.push(sent.length ? `${sent.join(" and ")} sent` : "no alerts sent");
  if (s.annotations || s.proposals) parts.push(`bots added ${plural(s.annotations + s.proposals, "note")}`);
  const failed = s.alerts_failed + s.cycles_failed;
  parts.push(failed ? `${plural(s.alerts_failed, "alert")} failed` : "nothing failed");
  const txt = parts.join(", ");
  return txt.charAt(0).toUpperCase() + txt.slice(1) + ".";
}

// Decided "no": kept out of Top picks / Worth a look (still in Opportunities with "Show ones I passed on").
const PASSED = ["no_bid", "not_interested", "lost", "not_useful"];
const REJECTED_TAB = "Rejected Notices";

const RESEARCH_TAB = "Market Research - Review Later";

export async function render(el, { params = {}, ctx, isCurrent }) {
  mount(el, html`<div class="hero">${skeleton()}</div><div class="section">${skeleton(2)}</div>`);
  let sys, act, picks, maybes, dueSoon, research, rejected;
  try {
    [sys, act, picks, maybes, dueSoon, research, rejected] = await Promise.all([
      ctx.refreshSystem(),
      get("/activity"),
      // A notice marked Bid is a top pick even when the scorer rated it below Interested.
      get("/opportunities", { bucket: "interested", also_labels: ["bid"], limit: 20, exclude_labels: PASSED,
                              pursuit: "bid" }),
      get("/opportunities", { bucket: "maybe", limit: 6, exclude_labels: PASSED, pursuit: "bid" }),
      // Marked Interested or Bid stays here even when the notice is market research.
      // Every one of them, not the first few: a later deadline must not fall off.
      get("/opportunities", { bucket: ALL_BUCKETS, labels: ["interested", "bid"], sort: "deadline", limit: 100 }),
      get("/opportunities", { bucket: ["interested", "maybe"], limit: 20, exclude_labels: PASSED,
                              pursuit: "capture", sort: "deadline" }),
      get("/opportunities", { rejected: true, sort: "updated", limit: 20 }),
    ]);
  } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
  if (!isCurrent()) return;
  sys = sys || {};
  const s = act.summary;
  const sinceTxt = act.since_source === "last_visit"
    ? html`Since your last visit <span class="since">(${fmtWhen(act.since)})</span>:`
    : act.since_source === "default" ? html`In the last 24 hours:` : html`Since ${fmtWhen(act.since)}:`;
  const tile = (label, value, opts = {}) => html`
    <a class="kpi${opts.hot && value ? " hot" : ""}" href="${opts.href || "#/activity"}">
      <div class="label">${label}</div>
      <div class="value ${value ? "" : "zero"}">${num(value)}</div>
      <div class="sub ${opts.subClass || ""}">${opts.sub || ""}</div></a>`;
  const events = timelineEvents(act).slice(0, 14);
  const notes = act.annotations.slice(0, 3);
  const pending = ctx.state.pendingProposals;
  const best = sys.best_this_week;
  const firstName = (ctx.state.user || "julio").replace(/^./, (c) => c.toUpperCase());
  const nextScan = sys.next_cycle_at ? untilText(sys.next_cycle_at) : "—";

  mount(el, html`
    <section class="hero" aria-labelledby="brief-h">
      <div class="label primary">01 / Brief · ${todayLong()}</div>
      <h1 id="brief-h">${greeting()}, <span class="accent">${firstName}</span></h1>
      <p class="summary">${sinceTxt} ${summarySentence(s)}</p>
      <div class="label" style="margin-top:12px">Last scan ${ago(sys.last_cycle_at)} · next ${nextScan} · digest ${sys.digest_sent_today ? "sent today" : untilText(sys.next_digest_at)}</div>
      ${(sys.scan_warnings || []).map((w) => html`<div class="label warn" style="margin-top:6px">${w}</div>`)}
    </section>
    <div class="kpis">
      ${tile("New interested", s.new_interested, { hot: true, href: "#/opportunities?bucket=interested&sort=posted", sub: `${num(picks.total)} open bid${picks.total === 1 ? "" : "s"}` })}
      ${tile("New maybe", s.new_maybe, { href: "#/opportunities?bucket=maybe&sort=posted", sub: `${num(maybes.total)} open bid${maybes.total === 1 ? "" : "s"}` })}
      ${tile("Amended", s.amended, { href: "#/activity", sub: s.dropped ? `${s.dropped} dropped off` : "deadline or text changed" })}
      ${tile("Due in 7 days", s.due_7_days, { hot: true, href: "#/opportunities?due=7&sort=deadline", sub: "bids only" })}
      ${tile("Alerts sent", s.emails_sent + s.webhooks_sent, {
        href: "#/activity?tab=alerts", sub: s.alerts_failed ? `${s.alerts_failed} failed` : "none failed",
        subClass: s.alerts_failed ? "danger" : "" })}
    </div>

    <div class="tabs section" role="tablist" aria-label="Bids or market research">
      <button type="button" role="tab" data-brief-tab="bids" aria-selected="${!params.tab}">Bids</button>
      <button type="button" role="tab" data-brief-tab="research" aria-selected="${params.tab === "research"}">${RESEARCH_TAB} <span class="tabular">${num(research.total)}</span></button>
      <button type="button" role="tab" data-brief-tab="rejected" aria-selected="${params.tab === "rejected"}">${REJECTED_TAB} <span class="tabular">${num(rejected.total)}</span></button>
    </div>
    <div id="brief-bids" ${params.tab ? "hidden" : ""}>
    <div class="grid-2">
      <div>
        <div class="section-head"><h2>Top picks</h2><a class="small" href="#/opportunities?bucket=interested">All interested →</a></div>
        <div class="picks" id="picks">
          ${picks.items.length ? picks.items.map((o) => pickCard(o)) : empty(
            "No interested matches right now.",
            html`The scanner is tracking ${num(sys.total_notices)} set-aside notices${best ? html`; the best new one this week scored <strong style="display:inline">${Math.round(best.score)}</strong> (<a href="#/opp/${encodeURIComponent(best.notice_id)}">${best.title}</a>)` : ""}. Interested starts at 50.`)}
        </div>

        <div class="section-head section"><h2>Worth a look</h2><a class="small" href="#/opportunities?bucket=maybe">All maybes →</a></div>
        <div class="card flush list">
          ${maybes.items.length ? maybes.items.map((o) => html`
            <a class="list-item" href="#/opp/${encodeURIComponent(o.notice_id)}">
              ${scoreRing(o.score, { size: "sm", bucket: o.bucket })}
              <div class="grow"><div class="t">${o.title}</div><div class="s">${agency(o)}</div></div>
              ${due(o.response_deadline)}
            </a>`) : html`<div style="padding:16px">${empty("No maybes open.", "Maybes score 35–49: worth a glance, not an alert.")}</div>`}
        </div>
      </div>

      <div>
        <div class="section-head"><h2>Due soon</h2><a class="small" href="#/pipeline">Pipeline →</a></div>
        <div class="card flush list">
          ${dueSoon.items.length ? dueSoon.items.map((o) => html`
            <a class="list-item" href="#/opp/${encodeURIComponent(o.notice_id)}">
              <div class="grow"><div class="t">${o.title}</div><div class="s">${labelBadge(o.label)} ${captureBadge(o.pursuit)} ${agency(o)}</div></div>
              ${due(o.response_deadline)}
            </a>`) : html`<div style="padding:16px">${empty("Nothing marked yet.", "Mark a notice Interested or Bid and it shows here, soonest deadline first.")}</div>`}
        </div>

        <div class="section-head section"><h2>What happened</h2><a class="small" href="#/activity">Full log →</a></div>
        <div class="card">
          ${events.length ? timeline(events) : empty("Quiet since your last visit.", "No scans, alerts or bot actions in this window.")}
        </div>

        <div class="section-head section"><h2>Bots said</h2><a class="small" href="#/bots">Bots →</a></div>
        <div class="card stack">
          ${pending ? html`<a class="btn" href="#/bots">${plural(pending, "proposal")} waiting for your review</a>` : html`<div class="muted small">No rule proposals waiting.</div>`}
          ${notes.length ? notes.map((n) => {
            const text = noteBody(n);
            return html`
            <div><div class="label">${noteLabel(n, { author: true })}</div>
              <a href="#/opp/${encodeURIComponent(n.notice_id)}" class="small">${n.title}</a>
              <div class="small muted">${text.length > 200 ? text.slice(0, 200) + "…" : text}</div></div>`;
          })
            : html`<div class="muted small">No new bot notes ${act.since_source === "last_visit" ? "since your last visit" : "in the last 24 hours"}.</div>`}
        </div>
        ${scanHealth(sys)}
      </div>
    </div>
    </div>
    <div id="brief-research" ${params.tab === "research" ? "" : "hidden"}>
      <div class="section-head">
        <h2>${RESEARCH_TAB}</h2>
        <a class="small" href="#/opportunities?pursuit=capture">All ${num(research.total)} →</a>
      </div>
      <p class="small muted" style="margin-top:0">Not a bid yet. Sources sought, requests for information, presolicitations, special notices, and white-paper calls. Look at these after the bids.</p>
      <div class="card flush list">
        ${research.items.length ? research.items.map((o) => html`
          <a class="list-item" href="#/opp/${encodeURIComponent(o.notice_id)}">
            ${scoreRing(o.score, { size: "sm", bucket: o.bucket })}
            <div class="grow"><div class="t">${o.title}</div>
              <div class="s">${captureBadge(o.pursuit)} <span class="badge">${o.type || "Notice"}</span> ${agency(o)}</div></div>
            ${due(o.response_deadline)}
          </a>`) : html`<div style="padding:16px">${empty("No market research waiting.", "Sources sought, RFIs, presolicitations, special notices, and white-paper calls land here.")}</div>`}
      </div>
    </div>
    <div id="brief-rejected" ${params.tab === "rejected" ? "" : "hidden"}>
      <div class="section-head">
        <h2>${REJECTED_TAB}</h2>
        <a class="small" href="#/opportunities?tab=rejected">All ${num(rejected.total)} →</a>
      </div>
      <p class="small muted" style="margin-top:0">Notices you rejected, with the reason and what you wrote. They stay here. The scorer's automatic drops are a different list.</p>
      <div class="card flush list">
        ${rejected.items.length ? rejected.items.map((o) => html`
          <a class="list-item" href="#/opp/${encodeURIComponent(o.notice_id)}">
            ${scoreRing(o.rejection_score != null ? o.rejection_score : o.score, { size: "sm", bucket: o.bucket })}
            <div class="grow"><div class="t">${o.title}</div>
              <div class="s">${labelBadge(o.rejection_reason)} ${captureBadge(o.pursuit)} <span class="badge">${o.rejection_notice_type || o.type || "Notice"}</span></div>
              ${o.rejection_note ? html`<div class="s">${o.rejection_note}</div>` : ""}</div>
            ${due(o.response_deadline)}
          </a>`) : html`<div style="padding:16px">${empty("You have not rejected anything.", "Reject a notice and say why. Not interested, no-bid, lost, and not useful all stay on this list.")}</div>`}
      </div>
    </div>`);

  function showBriefTab(name) {
    const researchOn = name === "research";
    el.querySelector("#brief-bids").hidden = name !== "bids";
    el.querySelector("#brief-research").hidden = !researchOn;
    el.querySelector("#brief-rejected").hidden = name !== "rejected";
    el.querySelectorAll("[data-brief-tab]").forEach((b) => {
      b.setAttribute("aria-selected", String(b.dataset.briefTab === name));
    });
    const hash = name === "bids" ? "#/brief" : `#/brief?tab=${name}`;
    if (location.hash !== hash) history.replaceState(null, "", hash);
  }
  el.querySelector(".tabs").addEventListener("click", (e) => {
    const b = e.target.closest("[data-brief-tab]");
    if (b) showBriefTab(b.dataset.briefTab);
  });

  bindQuickActions(el.querySelector("#picks"));
  post("/auth/seen").catch(() => {});
}
