// Bid readiness: every live bid ranked by hours to its deadline (Eastern), a
// four-item checklist (six for hardware resale bids), and hygiene badges for stale statuses. Archive only
// clears a bid from this queue; the lead, its status and Opportunities stay
// exactly as they are, and Restore brings it back.
import { get, patch, post } from "../api.js";
import { empty, errorBox, html, labelBadge, mount, plural, skeleton, toast, yearNote } from "../ui.js";
import { portalLoginBadge } from "./common.js";

const FILTERS = [
  ["active", "All active"],
  ["expired", "Expired / Past deadline"],
  ["due_24h", "Due under 24h"],
  ["due_72h", "Due under 72h"],
  ["stale", "Stale hygiene"],
  ["archived", "Hygiene archived"],
  ["audit", "Audit history"],
];
const CHECKS = [
  ["has_folder", "Folder"],
  ["has_compliance_matrix", "Compliance matrix"],
  ["has_pricing_workbook", "Pricing workbook"],
];
// Hardware resale bids only (Dec 22): the price that wins usually comes from the
// maker's government bid pricing or a registered deal, and buyers compare with GSA.
const HW_CHECKS = [
  ["has_bid_pricing", "Bid pricing or deal registration asked", "Asked the distributor for the maker's government bid pricing, or registered the deal"],
  ["has_gsa_check", "GSA Advantage price checked", "Looked up the named part numbers on GSA Advantage: buyers often compare quotes with GSA prices"],
];
const URGENCY_CLASS = { expired: "urgent", "critical_<24h": "urgent", "urgent_<72h": "urgent", "upcoming_<7d": "soon", later: "later", no_deadline: "later" };
const BADGE_CLASS = { critical: "fail", warning: "warnb", info: "muted" };
const ACTION_TEXT = { archive: "Archived from Readiness", restore: "Restored to Readiness", checklist: "Checklist changed" };
const STATUS_TEXT = { bid: "Bid", research: "Research", interested: "Interested", no_bid: "No-bid", not_interested: "Not interested", cancelled: "Cancelled", lost: "Lost", won: "Won", not_useful: "Not useful" };
// While the page stays open the countdowns, buckets and badges are refreshed in the background.
const REFRESH_MS = 60_000;
const ARCHIVE_HELP = "Clears this bid from the Readiness queue only. The lead is not deleted, its status does not change, and it stays in Opportunities. You can restore it here at any time.";

let view = "active";

function kpi(label, value, sub, tone, filter) {
  return html`<a class="kpi ${tone || ""}" href="#/readiness?view=${filter}" data-filter="${filter}"><div class="label">${label}</div><div class="value ${Number(value) === 0 ? "zero" : ""}">${value}</div><div class="sub">${sub}</div></a>`;
}

function countdown(i) {
  return html`<span class="due ${URGENCY_CLASS[i.urgency_bucket] || "later"} rd-count" title="${i.deadline_et || "No deadline set"}">${i.countdown_label}</span>`;
}

function badges(i) {
  return (i.hygiene_badges || []).map((b) => html`<span class="badge ${BADGE_CLASS[b.severity] || "muted"}" title="${b.detail}">${b.label}</span> `);
}

function statusPill(i) {
  if (!i.status) return html`<span class="badge muted">No status</span>`;
  // Show the word exactly as stored (bid, review, BID_APPROVED); colour it by what it means.
  if (i.status === i.status_normalized && STATUS_TEXT[i.status]) return labelBadge(i.status);
  return html`<span class="badge label-${i.status_normalized || "none"}" title="Means: ${i.status_label}">${i.status}</span>`;
}

function checklist(i) {
  const c = i;
  const quoteNote = c.distributor_quote_source === "manual"
    ? `${c.distributor_quote_note}. Choose "Follow quotes" to go back to the Distributors page.`
    : c.distributor_quote_note;
  return html`<div class="rd-checks" role="group" aria-label="Readiness checklist">
    ${CHECKS.map(([k, label]) => html`<label class="rd-check"><input type="checkbox" data-check="${k}" data-id="${i.notice_id}" ${c[k] ? "checked" : ""}> ${label}</label>`)}
    <label class="rd-check" title="${quoteNote}">
      <input type="checkbox" data-check="has_distributor_quote" data-id="${i.notice_id}" ${c.has_distributor_quote ? "checked" : ""}> Distributor quote
      <span class="small muted">(${c.distributor_quote_source === "manual" ? "set by hand" : c.distributor_quote_auto_detected ? "auto-detected from Distributor Quotes" : "none found on Distributors"})</span>
    </label>
    ${c.distributor_quote_source === "manual" ? html`<button class="btn ghost sm" data-follow="${i.notice_id}" type="button">Follow quotes</button>` : ""}
    ${c.hardware_steps ? HW_CHECKS.map(([k, label, tip]) => html`<label class="rd-check" title="${tip}"><input type="checkbox" data-check="${k}" data-id="${i.notice_id}" ${c[k] ? "checked" : ""}> ${label}</label>`) : ""}
    <span class="badge ${c.is_fully_ready ? "okb" : "muted"} rd-score" title="${c.readiness_completed} of ${c.readiness_total} checklist items done">Ready ${c.readiness_score}</span>
  </div>`;
}

function head(i) {
  return html`<div class="rd-head">
    <div>
      <a class="rd-title" href="${i.link}">${i.title || i.notice_id}</a>
      <div class="small muted">${i.agency || "Agency not listed"}${i.solicitation_number ? html` · ${i.solicitation_number}` : ""}</div>
    </div>
    <div class="rd-when">${countdown(i)}${i.deadline_et ? html`<div class="small muted">${i.deadline_et}${yearNote(i)}</div>` : ""}</div>
  </div>
  <div class="rd-badges">${statusPill(i)} ${i.submitted ? html`<span class="badge okb">Marked submitted</span> ` : ""}${badges(i)}${i.is_expired ? "" : portalLoginBadge(i.portal_guard, i.hours_to_deadline)}</div>`;
}

const SOURCING_CLASS = { all_sourceable: "okb", needs_second_distributor: "warnb", locked_channel: "fail", unknown: "muted" };

/** Same-day quote lane: a hardware bid due within 72 hours and what pricing it today takes. */
function quickQuote(i) {
  const q = i.quick_quote;
  if (!q) return "";
  const s = q.sourcing;
  return html`<div class="rd-quick small" style="margin:6px 0;padding:6px 8px;border-left:3px solid var(--warn, #c80)">
    <strong>Same-day quote</strong>
    ${s ? html` · <span class="badge ${SOURCING_CLASS[s.status] || "muted"}" title="${s.note}">${s.label}</span>` : ""}
    · ${q.quote_requests ? html`<a href="#/approvals">${plural(q.quote_requests, "quote request")} staged${q.quote_requests_waiting ? `, ${q.quote_requests_waiting} waiting on you` : ""}</a>` : "no quote request staged yet"}
    ${q.compliance_flags.length ? html` · ${q.compliance_flags.map((f) => html`<span class="badge muted">${f.replace(/_/g, " ")}</span> `)}` : ""}
  </div>`;
}

function activeCard(i) {
  const blocked = (i.open_blockers || []).length;
  return html`<article class="card rd-card ${i.is_expired ? "is-expired" : ""} ${blocked ? "row-blocked" : ""}">
    ${head(i)}
    ${blocked ? html`<div class="small"><span class="badge fail">Blocked</span> ${i.open_blockers.join(" · ")}</div>` : ""}
    ${quickQuote(i)}
    ${checklist(i)}
    <div class="rd-actions">
      <button class="btn ghost sm" data-archive="${i.notice_id}" title="${ARCHIVE_HELP}">Archive (Hygiene)</button>
      <span class="small muted">Only clears it from this queue. The lead is never deleted and stays in Opportunities.</span>
    </div>
  </article>`;
}

function staleCard(i) {
  return html`<article class="card rd-card is-stale">
    ${head(i)}
    <p class="small" style="margin:6px 0">${(i.hygiene_badges || []).map((b) => b.detail).join(" ")}</p>
    <div class="rd-actions">
      <button class="btn ghost sm" data-archive="${i.notice_id}" title="${ARCHIVE_HELP}">Archive (Hygiene)</button>
      <span class="small muted">The status stays ${i.status_label}. Change it on the bid's page if it is wrong.</span>
    </div>
  </article>`;
}

function archivedCard(i) {
  return html`<article class="card rd-card is-archived">
    ${head(i)}
    <p class="small muted" style="margin:6px 0">Archived from Readiness by ${i.archived_by || "unknown"} on ${i.archived_at_et || "an unknown date"}${i.archived_previous_status ? html` (status then: ${i.archived_previous_status})` : ""}.${i.archive_reason ? html` Reason: ${i.archive_reason}` : ""}</p>
    <div class="rd-actions"><button class="btn sm" data-restore="${i.notice_id}">Restore</button><span class="small muted">Puts it back in the Readiness queue.</span></div>
  </article>`;
}

function auditTable(events) {
  if (!events.length) return empty("No Readiness history yet.", "Archive, restore and checklist changes show here, with who made them and when.");
  return html`<section class="card flush"><div class="oc-wrap"><table class="oc-table rd-audit">
    <thead><tr><th>When (Eastern)</th><th>Who</th><th>What</th><th>Status then</th><th>Notice</th><th>Reason</th></tr></thead>
    <tbody>${events.map((e) => html`<tr class="oc-row">
      <td class="tabular" data-th="When (Eastern)">${e.created_at_et || ""}</td><td data-th="Who">${e.actor}</td><td data-th="What">${ACTION_TEXT[e.action] || e.action}</td>
      <td data-th="Status then">${e.previous_status || "—"}</td>
      <td data-th="Notice"><a href="#/opp/${encodeURIComponent(e.notice_id)}">${e.title || e.notice_id}</a></td>
      <td data-th="Reason">${e.reason || (e.action === "checklist" && e.detail ? Object.keys(e.detail).map((k) => k.replace(/_/g, " ")).join(", ") : "—")}</td>
    </tr>`)}</tbody></table></div></section>`;
}

function section(data) {
  const active = data.items || [];
  const archived = data.archived_items || [];
  const staleItems = data.stale_items || [];
  if (view === "archived") {
    return archived.length ? archived.map(archivedCard)
      : empty("Nothing archived from Readiness.", "Archived bids show here with who archived them and why. Restore puts one back in the queue.");
  }
  if (view === "audit") return auditTable(data.recent_audit || []);
  if (view === "stale") {
    const activeStale = active.filter((i) => (i.hygiene_badges || []).some((b) => b.code === "stale_status"));
    if (!activeStale.length && !staleItems.length) return empty("No stale statuses.", "Every bid's status matches its deadline and quotes.");
    return html`${activeStale.map(activeCard)}${staleItems.length ? html`<div class="section-head" style="margin-top:18px"><h2>Closed bids to check</h2></div>${staleItems.map(staleCard)}` : ""}`;
  }
  const b = (i) => i.urgency_bucket;
  const shown = view === "expired" ? active.filter((i) => b(i) === "expired")
    : view === "due_24h" ? active.filter((i) => b(i) === "critical_<24h")
    : view === "due_72h" ? active.filter((i) => b(i) === "critical_<24h" || b(i) === "urgent_<72h")
    : active;
  if (!shown.length) return empty("Nothing here.", view === "active" ? "No bid is marked Bid, Review, Research or Interested right now." : "No active bid matches this filter.");
  return shown.map(activeCard);
}

export async function render(el, { params, isCurrent }) {
  if (params && FILTERS.some(([k]) => k === params.view)) view = params.view;
  mount(el, html`<div class="page-head"><div>
      <div class="label primary">Deadlines</div><h1>Readiness</h1>
    </div>
    <p class="small muted" style="margin:0;max-width:480px">Every live bid, blocked ones first in red, then soonest deadline, in Eastern time. Tick off the folder, compliance matrix, pricing workbook and distributor quote. Archive only clears a bid from this page; it never deletes a lead, changes its status, or hides it from Opportunities.</p>
  </div><div id="rd-body">${skeleton(3)}</div>`);
  const body = el.querySelector("#rd-body");
  let data = null;
  let inflight = null;     // the one fetch in progress; refreshes never overlap
  let busy = 0;            // archive / restore / checklist saves in progress
  let timer = null;

  // The router reuses `el` for the next page, so "still mounted" means this route is current
  // and our own #rd-body is still in the document.
  const mounted = () => isCurrent() && body.isConnected;

  function load({ background = false } = {}) {
    if (inflight) return inflight;
    inflight = (async () => {
      try {
        const fresh = await get("/api/opportunities/readiness");
        if (!mounted()) return;
        // A background refresh never repaints over a save in progress or a pending checkbox.
        if (background && (busy || body.querySelector("input[data-check]:disabled, button:disabled"))) return;
        data = fresh;
        paint();
      } catch (err) {
        if (!mounted()) return;
        // In the background keep showing the last good list; only a first load shows the error.
        if (!background || !data) mount(body, errorBox(err));
      } finally {
        inflight = null;
      }
    })();
    return inflight;
  }

  function teardown() {
    if (timer) clearInterval(timer);
    timer = null;
    document.removeEventListener("visibilitychange", onVisible);
  }

  function refresh() {
    if (!mounted()) { teardown(); return; }
    if (!document.hidden) load({ background: true });
  }

  function onVisible() {
    if (!mounted()) { teardown(); return; }
    if (!document.hidden) refresh();
  }

  function paint() {
    const c = data.summary;
    const staleTotal = c.stale_status_active_count + c.stale_candidate_count;
    mount(body, html`
      <div class="kpis rd-kpis">
        ${kpi("Active", c.active_count, `as of ${data.generated_at_et}`, "", "active")}
        ${kpi("Past deadline", c.past_deadline_count, c.stale_status_active_count ? `${plural(c.stale_status_active_count, "stale status", "stale statuses")}` : "still marked active", c.past_deadline_count ? "bad" : "", "expired")}
        ${kpi("Due under 24h", c.due_under_24h_count, "act today", c.due_under_24h_count ? "hot" : "", "due_24h")}
        ${kpi("Due under 72h", c.due_under_72h_count, "includes the next 24 hours", "", "due_72h")}
        ${kpi("Fully ready (4/4)", c.fully_ready_count, "every checklist item done", "", "active")}
        ${kpi("Hygiene archived", c.hygiene_archived_count, "cleared from this queue; still in Opportunities", "", "archived")}
      </div>
      <div class="chips rd-filters" role="toolbar" aria-label="Filter" style="margin:18px 0 14px">
        ${FILTERS.map(([k, label]) => html`<button class="chip" data-view="${k}" aria-pressed="${view === k ? "true" : "false"}">${label}${k === "stale" && staleTotal ? ` (${staleTotal})` : ""}</button>`)}
      </div>
      <div class="rd-list">${section(data)}</div>`);
  }

  async function act(fn, okMsg) {
    busy += 1;
    try {
      const out = await fn();
      toast(out && out.message ? out.message : okMsg);
    } catch (err) {
      toast(err.message || String(err), { error: true });
    } finally {
      busy -= 1;
    }
    if (inflight) await inflight;     // let a background fetch that started earlier finish first
    await load();
  }

  body.addEventListener("click", (e) => {
    const t = e.target.closest("[data-view],[data-filter],[data-archive],[data-restore],[data-follow]");
    if (!t) return;
    if (t.dataset.view || t.dataset.filter) {
      e.preventDefault();
      view = t.dataset.view || t.dataset.filter;
      history.replaceState(null, "", `#/readiness?view=${view}`);
      if (data) paint();
      return;
    }
    const id = t.dataset.archive || t.dataset.restore || t.dataset.follow;
    t.disabled = true;
    if (t.dataset.archive) {
      const reason = window.prompt("Archive from Readiness. This does not delete the lead or change its status. Reason (optional):", "");
      if (reason === null) { t.disabled = false; return; }
      act(() => post(`/api/opportunities/${encodeURIComponent(id)}/hygiene-archive`, reason ? { reason } : {}), "Archived from Readiness.");
    } else if (t.dataset.restore) {
      act(() => post(`/api/opportunities/${encodeURIComponent(id)}/hygiene-restore`, {}), "Restored to Readiness.");
    } else {
      act(() => patch(`/api/opportunities/${encodeURIComponent(id)}/readiness`, { has_distributor_quote: null }), "Following the distributor quotes again.");
    }
  });

  body.addEventListener("change", (e) => {
    const t = e.target.closest("input[data-check]");
    if (!t) return;
    t.disabled = true;
    act(() => patch(`/api/opportunities/${encodeURIComponent(t.dataset.id)}/readiness`, { [t.dataset.check]: t.checked }), "Checklist saved.");
  });

  timer = setInterval(refresh, REFRESH_MS);
  document.addEventListener("visibilitychange", onVisible);
  await load();
}
