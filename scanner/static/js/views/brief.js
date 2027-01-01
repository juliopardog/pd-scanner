import { get, post } from "../api.js";
import {
  agency, ago, captureBadge, due, empty, errorBox, fmtWhen, greeting, html, labelBadge, mount, noteBody, noteLabel,
  num, plural, scoreRing, skeleton, staleNoteBadge, todayLong, toast, untilText,
} from "../ui.js";
import { bindQuickActions, bindStatusBox, pickCard, timeline, timelineEvents } from "./common.js";

const ALL_BUCKETS = ["interested", "maybe", "not_useful"];

/** Dec 26: the Brief's lead lists. Only the open tab's lists (and Pursuing, which
 *  the strip on top always shows) load in full; the rest load as counts only, and
 *  a tab's list loads when the tab is opened. */
const LISTS = {
  // Revenue side: real solicitations only.
  picks: { mine: true, unanswered: true, hide_decided: true, bucket: "interested", pursuit: "bid", limit: 50 },
  maybes: { mine: true, unanswered: true, hide_decided: true, bucket: "maybe", pursuit: "bid", limit: 50 },
  // Everything chosen to bid on, open or closed, until it is Won or rejected.
  pursuing: { mine: true, brief_pursuit: true, bucket: ALL_BUCKETS, labels: ["bid", "won"], pursuit: "bid",
              open_only: false, sort: "deadline", limit: 200 },
  interested: { mine: true, bucket: ALL_BUCKETS, labels: ["interested", "research"], pursuit: "bid",
                sort: "deadline", limit: 100, keep_pinned: true },
  // Market research side: not answered yet, then the ones being tracked or answered.
  research: { mine: true, unanswered: true, hide_decided: true, bucket: ["interested", "maybe"], limit: 50,
              pursuit: "capture", sort: "deadline" },
  tracking: { mine: true, brief_pursuit: true, bucket: ALL_BUCKETS, labels: ["research", "interested", "bid", "won"],
              pursuit: "capture", sort: "deadline", limit: 100, keep_pinned: true },
  rejected: { mine: true, rejected: true, sort: "updated", limit: 30 },
};
const ALWAYS_LISTS = ["pursuing"];
const TAB_LISTS = { new: ["picks", "maybes"], interested: ["interested"], research: ["research"],
                    tracking: ["tracking"], rejected: ["rejected"] };
// Tracked leads SAM.gov cancelled are counted across these lists for the warning on top.
const CANCEL_LISTS = ["interested", "tracking"];

function listsFor(tab) { return [...ALWAYS_LISTS, ...(TAB_LISTS[tab] || [])]; }

/** One list: in full, or just its total (limit 0) with no items yet. */
function getList(key, full) {
  if (full) return get("/opportunities", LISTS[key]);
  return get("/opportunities", { ...LISTS[key], limit: 0 }).then((r) => ({ ...r, items: [], partial: true }));
}
const KEY_STATUS = {
  ok: "OK", invalid: "rejected by SAM.gov", throttled: "throttled", not_set: "not set", unknown: "not checked yet",
};

function watchLine(w) {
  if (!w) return "";
  const s = w.by_status || {};
  const parts = ["CHANGED", "CANCELLED", "UNKNOWN", "OK"].filter((k) => s[k]).map((k) => `${k} ${num(s[k])}`);
  if (s.GONE) parts.push(`${num(s.GONE)} no longer on SAM.gov`);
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


// The briefing is Julio's inbox, split in two by the kind of notice:
//   Revenue: real solicitations that can be awarded and paid (pursuit "bid").
//   Market research: sources sought, RFIs, presolicitations, special notices and
//   white-paper calls (pursuit "capture"). No award comes from these.
// Answers count when they are his, or a bot's (stored on his behalf; a bot's rejection
// waits a day under Bot decided first). Once answered, the card moves:
// Bid/Won → Pursuing (Submitted once he marks it sent), Interested → Interested, Track → Tracking, a rejection → Rejected.
const PURSUING_TAB = "Pursuing";
const SUBMITTED_TAB = "Submitted";
const INTERESTED_TAB = "Interested";
const RESEARCH_TAB = "Market Research - Review Later";
const TRACKING_TAB = "Tracking";
const REJECTED_TAB = "Rejected Notices";
const BOT_TAB = "Bot decided";
const TABS = ["new", "pursuing", "submitted", "interested", "research", "tracking", "rejected", "bots"];
const REVENUE_NOTE = "Real solicitations: these can be awarded and paid.";
const RESEARCH_NOTE = "Sources sought, RFIs, presolicitations, special notices and white-paper calls. Nobody gets paid from these; answering one shapes the bid that may come later.";

function sideBanner(kind) {
  return kind === "revenue"
    ? html`<div class="side-banner revenue"><span class="side-tag">$ Revenue</span> ${REVENUE_NOTE}</div>`
    : html`<div class="side-banner research"><span class="side-tag">Market research</span> ${RESEARCH_NOTE}</div>`;
}

/** One bot status change with its one-tap Undo (and Keep, while a no-bid is on hold). */
function botMoveRow(m) {
  if (m.kind === "submitted") return botSubmittedRow(m);
  const when = m.held ? html`on hold, counts ${fmtWhen(m.counts_at)}` : ago(m.at);
  return html`<div class="list-item bot-move" data-move="${m.id}">
    <div class="grow">
      <div class="t"><a href="#/opp/${encodeURIComponent(m.notice_id)}">${m.title || m.notice_id}</a></div>
      <div class="s">${labelBadge(m.status)} by ${m.by_name || m.by} · ${when}</div>
      ${m.note ? html`<div class="s muted">${m.note.length > 160 ? m.note.slice(0, 160) + "…" : m.note}</div>` : ""}
    </div>
    ${m.undone_at ? html`<span class="small muted">${m.undone_by === "amendment" ? "Stale: notice changed" : "Undone"}</span>` : m.replaced ? html`<span class="small muted">Replaced</span>` : html`
      ${m.held ? html`<button type="button" class="btn ghost sm" data-keep="${m.id}" data-keep-notice="${m.notice_id}" data-status="${m.status}">Keep</button>` : ""}
      <button type="button" class="btn sm" data-undo="${m.id}">Undo</button>`}
  </div>`;
}

/** A bot marked a bid submitted for Julio. Undo takes the mark back (the status stays),
 *  or puts Julio's own record back if the bot changed one he had made. */
function botSubmittedRow(m) {
  return html`<div class="list-item bot-move" data-move-submitted="${m.notice_id}">
    <div class="grow">
      <div class="t"><a href="#/opp/${encodeURIComponent(m.notice_id)}">${m.title || m.notice_id}</a></div>
      <div class="s"><span class="badge">Submitted</span> by ${m.by_name || m.by} · ${ago(m.at)}</div>
      ${m.note ? html`<div class="s muted">${m.note}</div>` : ""}
    </div>
    <button type="button" class="btn sm" data-unsubmit="${m.notice_id}">Undo</button>
  </div>`;
}

/** Recap: what the bots changed in the last day, with Undo on each. */
function botRecap(moves) {
  const items = (moves && moves.items) || [];
  const live = items.filter((m) => !m.undone_at);
  return html`
    <div class="section-head section"><h2>Bots changed</h2>
      ${moves && moves.counts && moves.counts.held ? html`<a class="small" href="#/brief?tab=bots" data-goto-tab="bots">${num(moves.counts.held)} on hold →</a>` : ""}</div>
    <div class="card flush list" data-bot-moves>
      ${live.length ? live.slice(0, 6).map(botMoveRow)
        : html`<div style="padding:12px" class="muted small">No bot changed a status or marked a bid submitted in the last 24 hours.</div>`}
      ${live.length > 6 ? html`<details class="more-moves"><summary class="small" style="padding:8px 12px">Show ${num(live.length - 6)} more</summary>
        ${live.slice(6).map(botMoveRow)}</details>` : ""}
    </div>`;
}

/** Lean bids waiting on Julio (Dec 24 rule: a lean bid is a bid proposal whose reason
 * says LEAN BID). Read-only: Accept or Reject is on Needs the team. */
const LEAN_RX = /\blean[\s\-_]*bids?\b/i;

function leanBids(needs) {
  const rows = ((needs && needs.items) || []).flatMap((i) => (i.proposals || [])
    .filter((p) => p.status === "bid" && LEAN_RX.test(p.reason || ""))
    .map((p) => ({ ...p, title: i.title, due: i.due, deadline_year_corrected: i.deadline_year_corrected })));
  if (!rows.length) return "";
  return html`
    <div class="section-head section" data-lean-bids><h2>Lean bids <span class="tabular muted">${num(rows.length)}</span></h2>
      <a class="small" href="#/needs">Needs the team →</a></div>
    <p class="small muted" style="margin-top:0">A bot leans toward bidding these and is waiting on your call.</p>
    <div class="card flush list">${rows.map((p) => html`
      <a class="list-item" href="#/opp/${encodeURIComponent(p.notice_id)}" style="display:block">
        <div class="t">${p.title || p.notice_id}</div>
        <div class="s">Proposed by ${p.author} · ${ago(p.created_at)}${p.due ? html` · ${due(p.due, { of: p })}` : ""}</div>
        <div class="s muted">${(p.reason || "").length > 200 ? p.reason.slice(0, 200) + "…" : p.reason}</div>
      </a>`)}</div>`;
}

/** Dec 30: small replies bots sent without Julio's approval, today and yesterday, word
 *  for word. The same list goes to julio@ once a day. */
function smallReplies(r) {
  if (!r || !r.count) return "";
  const n = r.items.length, dry = r.items.every((x) => x.dry_run);
  return html`
    <div class="section-head section" data-small-replies><h2>${dry ? "Would have gone without your OK" : "Sent without your OK"} <span class="tabular muted">${num(n)}</span></h2></div>
    <p class="small muted" style="margin-top:0">Small replies from today and yesterday. ${dry ? "Dry run: nothing was sent." : "They also come to your inbox once a day."}</p>
    <div class="card flush list">${r.items.map((x) => html`
      <details class="list-item" style="display:block"><summary style="cursor:pointer">
          <span class="t">${x.subject}</span>
          <div class="s">${x.dry_run ? "Dry run · " : ""}${x.sent_by_name} to ${x.to.join(", ")}${x.cc.length ? ` · Cc: ${x.cc.join(", ")}` : ""} · ${fmtWhen(x.at)}</div></summary>
        <pre class="small" style="white-space:pre-wrap;margin:6px 0">${x.body}</pre>
        <a class="small" href="#/opp/${encodeURIComponent(x.notice_id)}">${x.solicitation_number || x.lead_title || x.notice_id}</a>
      </details>`)}</div>`;
}

function isPast(iso) { return !!iso && new Date(iso).getTime() < Date.now(); }

function pursuingStrip(items) {
  const open = items.filter((o) => o.label === "bid" && !isPast(o.response_deadline));
  if (!items.length) return "";
  const next = open.find((o) => o.response_deadline);
  return html`<a class="pursuing-strip" href="#/brief?tab=pursuing" data-goto-tab="pursuing">
    <span class="label">${PURSUING_TAB}</span>
    <strong class="tabular">${num(open.length)}</strong> open bid${open.length === 1 ? "" : "s"}
    ${next ? html`<span class="muted">· next due</span> <span class="grow">${next.title}</span> ${due(next.response_deadline, { of: next })}` : html`<span class="grow"></span>`}
    <span class="small">Open →</span></a>`;
}

/** Bids marked submitted (bid tracking): sent date, his price, and what Award watch found. */
function money(v) { return v == null ? "no price saved" : "$" + Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 }); }

function awardLine(w) {
  if (!w || w.state === "watching") return html`<span class="badge">Watching for the award</span>`;
  if (w.state === "found") return html`<span class="badge label-won">Award posted</span> ${w.winner || "winner named"}${w.suggestion ? ` · looks ${w.suggestion}` : ""} · open it to confirm`;
  if (w.state === "confirmed") return html`<span class="badge">Settled</span>${w.suggestion ? ` ${w.suggestion}` : ""}${w.winner ? ` · ${w.winner}` : ""}`;
  return html`<span class="badge muted">Not watching</span>`;
}

function submittedTab(items) {
  if (!items.length) {
    return empty("No bids marked submitted yet.",
      "Open a bid in Pursuing and use Mark submitted, or have a bot mark it. It moves here with its award watch.");
  }
  return html`<div class="card flush list">${items.map((b) => html`
    <a class="list-item" href="#/opp/${encodeURIComponent(b.notice_id)}" style="display:block">
      <div class="t">${b.title || b.notice_id}${b.solicitation_number ? html` <span class="muted small">${b.solicitation_number}</span>` : ""}</div>
      <div class="s">Sent ${b.submitted_on} · ${money(b.total_price)}${b.contracting_officer ? ` · to ${b.contracting_officer}` : ""}${b.proposal_file ? ` · ${b.proposal_file}` : ""}</div>
      <div class="s" style="margin-top:4px">${awardLine(b.award_watch)}</div>
    </a>`)}</div>`;
}

/** Bids marked stale: still on record and still watched, but not in the Submitted count. */
function staleSection(items) {
  if (!items.length) return "";
  return html`
    <div class="section-head section" data-stale-bids><h2 class="muted">Stale, no award found</h2></div>
    <p class="small muted" style="margin-top:0">Not counted in Submitted. The award watch keeps looking.</p>
    <div class="card flush list">${items.map((b) => html`
      <a class="list-item muted" href="#/opp/${encodeURIComponent(b.notice_id)}" style="display:block">
        <div class="t">${b.title || b.notice_id}${b.solicitation_number ? html` <span class="muted small">${b.solicitation_number}</span>` : ""}</div>
        <div class="s">Sent ${b.submitted_on}${b.stale_note ? ` · ${b.stale_note}` : ""}</div>
      </a>`)}</div>`;
}

/** Market research answers that went out (sources sought, RFIs). Not Revenue bids. */
function responsesSection(items) {
  if (!items.length) return "";
  return html`
    <div class="section-head section" data-responses-sent><h2>Response sent <span class="tabular muted">${num(items.length)}</span></h2></div>
    <div class="card flush list">${items.map((b) => html`
      <a class="list-item" href="#/opp/${encodeURIComponent(b.notice_id)}" style="display:block">
        <div class="t">${b.title || b.notice_id}${b.solicitation_number ? html` <span class="muted small">${b.solicitation_number}</span>` : ""}</div>
        <div class="s"><span class="badge">Response sent ${b.submitted_on}</span>${b.contracting_officer ? ` to ${b.contracting_officer}` : ""}</div>
      </a>`)}</div>`;
}

function pursuingTab(items) {
  // Show the revenue badge on Pursuing without changing the shared score.
  items = items.map((o) => ({ ...o, pursuit: "bid" }));
  // SAM.gov cancelled it: out of Open bids, listed first (badged) until it is marked Cancelled.
  const cancelled = items.filter((o) => o.label === "bid" && o.sam_cancelled_at);
  const live = items.filter((o) => !(o.label === "bid" && o.sam_cancelled_at));
  const open = live.filter((o) => o.label === "bid" && !isPast(o.response_deadline));
  const waiting = live.filter((o) => o.label === "bid" && isPast(o.response_deadline));
  const won = items.filter((o) => o.label === "won");
  const section = (title, list, note) => list.length ? html`
    <div class="section-head section"><h2>${title} <span class="tabular muted">${num(list.length)}</span></h2></div>
    ${note ? html`<p class="small muted" style="margin-top:0">${note}</p>` : ""}
    <div class="picks">${list.map((o) => pickCard(o, { pursuing: true }))}</div>` : "";
  if (!items.length) {
    return empty("No bids being pursued yet.", "Click Bid on a notice in New and it moves here.");
  }
  return html`
    ${section("Cancelled on SAM.gov", cancelled, "The agency cancelled these. Press Mark cancelled to close each one; it is not counted as a no-bid.")}
    ${section("Open bids", open, "Soonest deadline first.")}
    ${section("Deadline passed · waiting on award", waiting, "Mark Won, or Lost / drop it, when you hear back.")}
    ${section("Won", won)}`;
}

const RULE_KIND = { clearance: "clearance", restricted_vehicle: "contract vehicle", finalist: "AI blocker check" };

/** Open leads the Dec 22 rules rejected, so a wrong reject is easy to catch. */
function ruleRejectsLine(r) {
  if (!r || !r.total) return "";
  const parts = Object.entries(r.counts || {}).filter(([, n]) => n).map(([k, n]) => `${n} ${RULE_KIND[k] || k}`);
  return html`<details class="small" style="margin-top:6px"><summary class="label warn">${plural(r.total, "open lead")} rejected by the new rules (${parts.join(", ")}). Check none of them should stay.</summary>
    <ul class="small" style="margin:6px 0 0;padding-left:18px">${(r.items || []).map((i) => html`<li><a href="#/opp/${encodeURIComponent(i.notice_id)}">${i.title}</a> <span class="muted">· ${RULE_KIND[i.kind] || i.kind}${i.reason ? ` · ${i.reason}` : ""}</span></li>`)}</ul>
    ${r.total > (r.items || []).length ? html`<p class="muted small" style="margin:4px 0 0">Showing the ${(r.items || []).length} due soonest.</p>` : ""}</details>`;
}

export async function render(el, { params = {}, ctx, isCurrent }) {
  mount(el, html`<div class="hero">${skeleton()}</div><div class="section">${skeleton(2)}</div>`);
  let tab = TABS.includes(params.tab) ? params.tab : "new";
  let refreshing = false;

  const loaded = new Set();     // lists loaded in full
  const loading = new Map();    // list key -> its request, while it is on the way
  let current = null;

  /** Everything the Brief shows, with `full` lists in full and the rest as counts. */
  async function load(full) {
    const keys = Object.keys(LISTS);
    const fullSet = new Set(full);
    const [sys, act, moves, submitted, ruleRejects, needs, small, guard, lists, cancelled] = await Promise.all([
      ctx.refreshSystem(),
      get("/activity"),
      // Bot recap and the "Bot decided" hold list (owner only; an older server just shows none).
      get("/bot-moves", { hours: 24 }).catch(() => ({ items: [], counts: {} })),
      // Bids marked submitted (an older server just shows none).
      get("/submitted-bids").catch(() => ({ items: [] })),
      // Open leads the Dec 22 rules rejected (an older server just shows none).
      get("/rejects/new-rules", { limit: 10 }).catch(() => null),
      // Proposals waiting on Julio, for the Lean bids list (an older server just shows none).
      get("/needs-julio").catch(() => null),
      // Emails bots sent without his approval (an older server just shows none).
      get("/send/small-replies", { days: 2 }).catch(() => null),
      // Bids that need a portal upload, and whether the saved login is confirmed (an older server shows none).
      get("/api/portal-guard").catch(() => ({ items: [] })),
      Promise.all(keys.map((k) => getList(k, fullSet.has(k)))),
      // SAM.gov-cancelled counts for lists that are not loaded in full.
      Promise.all(CANCEL_LISTS.map((k) => fullSet.has(k) ? null
        : get("/opportunities", { ...LISTS[k], sam_cancelled: true, limit: 0 }).then((r) => r.total).catch(() => 0))),
    ]);
    keys.forEach((k) => { if (fullSet.has(k)) loaded.add(k); else loaded.delete(k); });
    const portal = new Map(guard.items.map((g) => [g.notice_id, g]));
    const at = keys.indexOf("pursuing");       // always loaded in full
    lists[at] = { ...lists[at], items: lists[at].items.map((o) => ({ ...o, portal_guard: portal.get(o.notice_id) })) };
    return { sys, act, moves, submitted, ruleRejects, needs, small,
             lists: Object.fromEntries(keys.map((k, i) => [k, lists[i]])),
             cancelled: Object.fromEntries(CANCEL_LISTS.map((k, i) => [k, cancelled[i]])) };
  }

  /** A list the open tab needs but that has only its count yet. */
  function wait(list, render) { return list.partial ? skeleton(2) : render(); }

  function draw(d) {
    current = d;
    let { sys, act, moves, submitted, ruleRejects, needs, small } = d;
    let { picks, maybes, pursuing, interested, research, tracking, rejected } = d.lists;
    // Submitted holds Revenue bids only; responses go under Tracking (an older server sends just items).
    const sentItems = (submitted && submitted.items) || [];
    const responses = (submitted && submitted.responses) || [];
    const stale = (submitted && submitted.stale) || [];
    // A bid he marked submitted leaves Pursuing for the Submitted tab (a Won stays in Pursuing).
    const sent = new Set([...sentItems, ...responses, ...stale].map((b) => b.notice_id));
    pursuing = { ...pursuing, items: pursuing.items.filter((o) => !(o.label === "bid" && sent.has(o.notice_id))) };
    // An answered RFI shows under Tracking, so it doesn't show again under Interested.
    const answered = new Set(responses.map((b) => b.notice_id));
    const stillInterested = interested.items.filter((o) => !answered.has(o.notice_id));
    interested = { ...interested, items: stillInterested,
                   total: interested.total - (interested.items.length - stillInterested.length) };
    const held = ((moves && moves.items) || []).filter((m) => m.held && !m.undone_at);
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
    const openBids = pursuing.items.filter((o) => o.label === "bid" && !o.sam_cancelled_at && !isPast(o.response_deadline)).length;
    // Tracked leads SAM.gov cancelled that nobody has marked Cancelled yet. A list loaded
    // only as a count adds its own cancelled count (the lists never share a lead).
    const samCancelled = new Set([...pursuing.items, ...interested.items, ...tracking.items]
      .filter((o) => o.sam_cancelled_at && o.label !== "cancelled").map((o) => o.notice_id)).size
      + CANCEL_LISTS.reduce((n, k) => n + (d.lists[k].partial ? (d.cancelled[k] || 0) : 0), 0);
    const newCount = picks.total + maybes.total;
    const tabBtn = (name, text, count, cls = "") => html`
      <button type="button" role="tab" class="${cls}" data-brief-tab="${name}" aria-selected="${tab === name}">
        ${text} <span class="tabular" data-tab-count="${name}">${num(count)}</span></button>`;
    mount(el, html`
      <section class="hero" aria-labelledby="brief-h">
        <div class="label primary">01 / Brief · ${todayLong()}</div>
        <h1 id="brief-h">${greeting()}, <span class="accent">${firstName}</span></h1>
        <p class="summary">${sinceTxt} ${summarySentence(s)}</p>
        <div class="label" style="margin-top:12px">Last scan ${ago(sys.last_cycle_at)} · next ${nextScan} · digest ${sys.digest_sent_today ? "sent today" : untilText(sys.next_digest_at)}</div>
        ${(sys.scan_warnings || []).map((w) => html`<div class="label warn" style="margin-top:6px">${w}</div>`)}
        ${ruleRejectsLine(ruleRejects)}
        ${samCancelled ? html`<div class="label danger" style="margin-top:6px">${plural(samCancelled, "tracked notice")} cancelled on SAM.gov. Open Pursuing or Interested to mark ${samCancelled === 1 ? "it" : "them"} Cancelled.</div>` : ""}
      </section>
      <div class="kpis">
        ${tile("Waiting for you", newCount, { hot: true, href: "#/brief", sub: `${num(picks.total)} strong · ${num(maybes.total)} maybe` })}
        ${tile("Pursuing", openBids, { hot: true, href: "#/brief?tab=pursuing", sub: "open bids you chose" })}
        ${tile("Amended", s.amended, { href: "#/activity", sub: s.dropped ? `${s.dropped} of yours dropped off` : "your leads that changed" })}
        ${tile("Due in 7 days", s.due_7_days, { hot: true, href: "#/opportunities?due=7&label=chosen&sort=deadline", sub: "pursuing or interested" })}
        ${tile("Alerts sent", s.emails_sent + s.webhooks_sent, {
          href: "#/activity?tab=alerts", sub: s.alerts_failed ? `${s.alerts_failed} failed` : "none failed",
          subClass: s.alerts_failed ? "danger" : "" })}
      </div>

      ${pursuingStrip(pursuing.items)}

      <div class="tabs grouped section" role="tablist" aria-label="Briefing">
        <div class="tab-group revenue" role="presentation">
          <span class="tab-group-label" aria-hidden="true">$ Revenue · can be awarded</span>
          <div class="tab-group-row" role="presentation">
            ${tabBtn("new", "New", newCount)}
            ${tabBtn("pursuing", PURSUING_TAB, openBids, "tab-hot")}
            ${tabBtn("submitted", SUBMITTED_TAB, sentItems.length)}
            ${tabBtn("interested", INTERESTED_TAB, interested.total)}
          </div>
        </div>
        <div class="tab-group research" role="presentation">
          <span class="tab-group-label" aria-hidden="true">Market research · no award</span>
          <div class="tab-group-row" role="presentation">
            ${tabBtn("research", RESEARCH_TAB, research.total)}
            ${tabBtn("tracking", TRACKING_TAB, tracking.total)}
          </div>
        </div>
        <div class="tab-group other" role="presentation">
          <span class="tab-group-label" aria-hidden="true">Passed</span>
          <div class="tab-group-row" role="presentation">
            ${tabBtn("rejected", REJECTED_TAB, rejected.total)}
            ${tabBtn("bots", BOT_TAB, held.length, held.length ? "tab-hot" : "")}
          </div>
        </div>
      </div>

      <div data-brief-panel="new" ${tab === "new" ? "" : "hidden"}>
      ${sideBanner("revenue")}
      <div class="grid-2">
        <div>
          <p class="small muted" style="margin-top:0">Only notices you have not answered. Interested, Bid or Reject moves a card to its tab.</p>
          <a class="chip" href="#/opportunities?fast_win=1">Fast-Win ≤$25K</a>
          <div class="section-head"><h2>Top picks</h2><a class="small" href="#/opportunities?bucket=interested">All interested →</a></div>
          <div class="picks" data-answerable>
            ${wait(picks, () => picks.items.length ? picks.items.map((o) => pickCard(o)) : empty(
              "Nothing new waiting for you.",
              html`The scanner is tracking ${num(sys.total_notices)} set-aside notices${best ? html`; the best new one this week scored <strong style="display:inline">${Math.round(best.score)}</strong> (<a href="#/opp/${encodeURIComponent(best.notice_id)}">${best.title}</a>)` : ""}. Interested starts at 50.`))}
          </div>

          <div class="section-head section"><h2>Worth a look</h2><a class="small" href="#/opportunities?bucket=maybe">All maybes →</a></div>
          <div class="picks" data-answerable>
            ${wait(maybes, () => maybes.items.length ? maybes.items.map((o) => pickCard(o))
              : html`<div class="card" style="padding:16px">${empty("No maybes waiting.", "Maybes score 35–49: worth a glance, not an alert.")}</div>`)}
          </div>
        </div>

        <div>
          <div class="section-head"><h2>What happened</h2><a class="small" href="#/activity">Full log →</a></div>
          <div class="card">
            ${events.length ? timeline(events) : empty("Quiet since your last visit.", "No scans, alerts or bot actions in this window.")}
          </div>

          ${smallReplies(small)}

          ${leanBids(needs)}

          ${botRecap(moves)}

          <div class="section-head section"><h2>Bots said</h2><a class="small" href="#/bots">Bots →</a></div>
          <div class="card stack">
            ${pending ? html`<a class="btn" href="#/bots">${plural(pending, "proposal")} waiting for your review</a>` : html`<div class="muted small">No rule proposals waiting.</div>`}
            ${notes.length ? notes.map((n) => {
              const text = noteBody(n);
              return html`
              <div><div class="label">${noteLabel(n, { author: true })} ${staleNoteBadge(n)}</div>
                <a href="#/opp/${encodeURIComponent(n.notice_id)}" class="small">${n.title}</a>
                <div class="small muted">${text.length > 200 ? text.slice(0, 200) + "…" : text}</div></div>`;
            })
              : html`<div class="muted small">No new bot notes ${act.since_source === "last_visit" ? "since your last visit" : "in the last 24 hours"}.</div>`}
          </div>
          ${scanHealth(sys)}
        </div>
      </div>
      </div>

      <div data-brief-panel="pursuing" ${tab === "pursuing" ? "" : "hidden"}>
        ${sideBanner("revenue")}
        <div class="section-head"><h2>${PURSUING_TAB}</h2><a class="small" href="#/pipeline">Pipeline →</a></div>
        <p class="small muted" style="margin-top:0">Every notice you marked Bid. Mark submitted moves it to Submitted; otherwise it stays here after the deadline until you mark it Won, or Lost / drop it.</p>
        <div data-answerable>${pursuingTab(pursuing.items)}</div>
      </div>

      <div data-brief-panel="submitted" ${tab === "submitted" ? "" : "hidden"}>
        ${sideBanner("revenue")}
        <div class="section-head"><h2>${SUBMITTED_TAB}</h2></div>
        <p class="small muted" style="margin-top:0">Bids that went in, newest first: the day sent, your price, and what Award watch has found. Open one to update it, confirm Won or Lost, or set the debrief reminder.</p>
        ${submittedTab(sentItems)}
        ${staleSection(stale)}
      </div>

      <div data-brief-panel="interested" ${tab === "interested" ? "" : "hidden"}>
        ${sideBanner("revenue")}
        <div class="section-head"><h2>${INTERESTED_TAB}</h2></div>
        <p class="small muted" style="margin-top:0">Real solicitations marked Interested or Research. Click Bid when you decide to go, or Reject.</p>
        <div class="picks" data-answerable>
          ${wait(interested, () => interested.items.length ? interested.items.map((o) => pickCard(o, { status: true }))
            : empty("Nothing marked Interested.", "Click Interested on a notice in New and it moves here."))}
        </div>
      </div>

      <div data-brief-panel="research" ${tab === "research" ? "" : "hidden"}>
        ${sideBanner("research")}
        <div class="section-head">
          <h2>${RESEARCH_TAB}</h2>
          <a class="small" href="#/opportunities?pursuit=capture">All →</a>
        </div>
        <p class="small muted" style="margin-top:0">Not answered yet. Track the ones worth answering or watching for the real solicitation; reject the rest.</p>
        <div class="picks" data-answerable>
          ${wait(research, () => research.items.length ? research.items.map((o) => pickCard(o))
            : empty("No market research waiting.", "Sources sought, RFIs, presolicitations, special notices, and white-paper calls land here."))}
        </div>
      </div>

      <div data-brief-panel="tracking" ${tab === "tracking" ? "" : "hidden"}>
        ${sideBanner("research")}
        <div class="section-head"><h2>Market research · ${TRACKING_TAB}</h2></div>
        <p class="small muted" style="margin-top:0">Market research you are answering or watching. When the agency posts the real solicitation it shows up under Revenue as a new notice.</p>
        ${responsesSection(responses)}
        <div class="picks${responses.length ? " section" : ""}" data-answerable>
          ${wait(tracking, () => tracking.items.length ? tracking.items.map((o) => pickCard(o))
            : empty("No market research tracked.", "Click Track on a notice in Market Research - Review Later and it moves here."))}
        </div>
      </div>

      <div data-brief-panel="rejected" ${tab === "rejected" ? "" : "hidden"}>
        <div class="section-head">
          <h2>${REJECTED_TAB}</h2>
          <a class="small" href="#/opportunities?tab=rejected">All ${num(rejected.total)} →</a>
        </div>
        <p class="small muted" style="margin-top:0">Notices you rejected, with the reason and what you wrote. They stay here. The scorer's automatic drops are a different list.</p>
        ${rejected.partial ? skeleton(2) : rejected.items.length ? html`<div class="card flush list">${rejected.items.map((o) => html`
          <a class="list-item" href="#/opp/${encodeURIComponent(o.notice_id)}">
            ${scoreRing(o.rejection_score != null ? o.rejection_score : o.score, { size: "sm", bucket: o.bucket })}
            <div class="grow"><div class="t">${o.title}</div>
              <div class="s">${labelBadge(o.rejection_reason)} ${captureBadge(o.pursuit)} <span class="badge">${o.rejection_notice_type || o.type || "Notice"}</span></div>
              ${o.rejection_note ? html`<div class="s">${o.rejection_note}</div>` : ""}</div>
            ${due(o.response_deadline, { of: o })}
          </a>`)}</div>` : html`<div class="card" style="padding:16px">${empty("You have not rejected anything.", "Reject a notice and say why. Not interested, no-bid, lost, and not useful all stay on this list.")}</div>`}
      </div>

      <div data-brief-panel="bots" ${tab === "bots" ? "" : "hidden"}>
        <div class="section-head"><h2>${BOT_TAB}</h2></div>
        <p class="small muted" style="margin-top:0">A bot's no-bid, not interested, lost or not useful waits here for a day before it counts as yours. Undo puts the notice back; Keep makes it yours now. If you do nothing, it counts when the day is up.</p>
        ${held.length ? html`<div class="card flush list" data-bot-moves>${held.map(botMoveRow)}</div>`
          : html`<div class="card" style="padding:16px">${empty("Nothing on hold.", "When a bot rejects a notice it shows up here first.")}</div>`}
      </div>`);

    el.querySelectorAll("[data-answerable]").forEach((box) => { bindQuickActions(box, { onDone: moved }); bindStatusBox(box); });
    el.querySelectorAll("[data-bot-moves]").forEach((box) => box.addEventListener("click", botAction));
    // Bound to elements this draw created, so a redraw never stacks listeners.
    el.querySelectorAll(".tabs, .pursuing-strip").forEach((node) => node.addEventListener("click", (e) => {
      const b = e.target.closest("[data-brief-tab], [data-goto-tab]");
      if (!b) return;
      e.preventDefault();
      showTab(b.dataset.briefTab || b.dataset.gotoTab);
    }));
  }

  function showTab(name) {
    tab = name;
    el.querySelectorAll("[data-brief-panel]").forEach((p) => { p.hidden = p.dataset.briefPanel !== name; });
    el.querySelectorAll("[data-brief-tab]").forEach((b) => {
      b.setAttribute("aria-selected", String(b.dataset.briefTab === name));
    });
    const hash = name === "new" ? "#/brief" : `#/brief?tab=${name}`;
    if (location.hash !== hash) history.replaceState(null, "", hash);
    loadTab(name);
  }

  /** Load the lists a tab needs the first time it is opened, then redraw in place. */
  async function loadTab(name) {
    const missing = (TAB_LISTS[name] || []).filter((k) => !loaded.has(k));
    if (!missing.length || !current) return;
    try {
      const got = await Promise.all(missing.map((k) => {
        if (!loading.has(k)) loading.set(k, getList(k, true).finally(() => loading.delete(k)));
        return loading.get(k);
      }));
      if (!isCurrent() || !current) return;
      missing.forEach((k, i) => { current.lists[k] = got[i]; loaded.add(k); });
      const y = window.scrollY;
      draw(current);
      window.scrollTo(0, y);
    } catch (err) {
      toast(err.message || "That list didn't load. Open the tab again.", { error: true });
    }
  }

  /** Undo (or Keep) a bot's status in one tap, then reload so every tab is right. */
  async function botAction(e) {
    const b = e.target.closest("[data-undo], [data-keep], [data-unsubmit]");
    if (!b) return;
    e.preventDefault();
    b.disabled = true;
    try {
      if (b.dataset.unsubmit) {
        const r = await post(`/opportunities/${encodeURIComponent(b.dataset.unsubmit)}/submitted/undo-bot`);
        toast(r && r.result === "restored" ? "Undone. Your own record of this bid is back."
          : "Undone. The bid is no longer marked submitted.");
      } else if (b.dataset.undo) {
        await post(`/bot-moves/${encodeURIComponent(b.dataset.undo)}/undo`);
        toast("Undone. The notice is back where it was.");
      } else {
        await post(`/opportunities/${encodeURIComponent(b.dataset.keepNotice)}/feedback`, { label: b.dataset.status });
        toast("Kept. It counts as yours now.");
      }
      await reloadQuietly();
    } catch (err) {
      b.disabled = false;
      toast(err.message || "That didn't work. Try again.", { error: true });
    }
  }

  async function reloadQuietly() {
    if (refreshing) return;
    refreshing = true;
    try {
      const data = await load([...new Set([...loaded, ...listsFor(tab)])]);
      if (!isCurrent()) return;
      const y = window.scrollY;
      draw(data);
      window.scrollTo(0, y);
    } finally { refreshing = false; }
  }

  /** He answered: take the card out now, then reload every tab quietly so it lands in its new place. */
  async function moved(id) {
    el.querySelectorAll(`[data-notice="${CSS.escape(id)}"]`).forEach((c) => c.remove());
    if (refreshing) return;
    refreshing = true;
    try {
      const data = await load([...new Set([...loaded, ...listsFor(tab)])]);
      if (!isCurrent()) return;
      const y = window.scrollY;
      draw(data);
      window.scrollTo(0, y);
    } catch { /* the card is already gone; the next visit reloads */ } finally { refreshing = false; }
  }

  let data;
  try { data = await load(listsFor(tab)); } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
  if (!isCurrent()) return;
  draw(data);
  post("/auth/seen").catch(() => {});
}
