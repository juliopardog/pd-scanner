// Pieces shared by several screens.
import { api, post } from "../api.js";
import {
  agency, ago, bidCallTag, CHANNEL, describeCycle, due, fitStaleBadge, fmtWhen, html, LABELS, labelBadge, place, plural,
  reasonList, REJECT_REASONS, samCancelledBadge, scoreRing, fastWinBadge, setAsideBadge, toast, topReasons, trackName,
} from "../ui.js";
import { compsLine } from "./awardintel.js";

/** Revenue (a real solicitation) or market research (no award comes from it). */
export const isResearch = (o) => o.pursuit === "capture";
export function sideBadge(o) {
  return isResearch(o)
    ? html`<span class="badge side research" title="Market research: sources sought, RFI, presolicitation, special notice or white-paper call. No award comes from this notice.">Market research</span>`
    : html`<span class="badge side revenue" title="A real solicitation: it can be awarded and paid.">$ Revenue</span>`;
}

/** Portal login guard: this bid is uploaded to a portal; does the saved login work? */
export function portalLoginBadge(g, hoursLeft = null) {
  if (!g || !g.needs_portal_upload) return "";
  if (g.status === "ok") {
    return html`<span class="badge okb" title="Counts until ${g.expires_at_et_display}">${g.portal_name} login confirmed by ${g.confirmed_by} at ${g.confirmed_at_et_display}</span>`;
  }
  const why = g.status === "expired" ? `The last confirmation expired at ${g.expires_at_et_display}.` : "Nobody has confirmed it yet.";
  const close = hoursLeft != null && hoursLeft <= 24;
  return html`<span class="badge ${close ? "fail" : "warnb"}" title="${g.portal_name}: ${why} Partner Finder checks the login and confirms it.">Portal login not confirmed</span>`;
}

/** Staged work on this lead waiting for Julio's OK (Approvals tab). */
export function waitingBadge(o) {
  const n = o.pending_actions_count || 0;
  if (!n) return "";
  const titles = (o.pending_actions || []).map((a) => a.title).join("; ");
  return html`<span class="badge warnb" title="${titles}">${n} waiting on you</span>`;
}

/** Dec 27: on Pursuing and Interested the card shows where the contract stands
 *  (last action, what we're waiting on, next step) in place of BidSculper's fit box.
 *  Whoever works on the contract updates it; it turns yellow when it goes stale. */
export function statusBox(o) {
  const b = o.status_box;
  const id = o.notice_id;
  const edit = html`<button class="btn sm ghost status-edit" type="button" data-status-edit="${id}">Update</button>`;
  const form = html`<form class="status-form" hidden data-status-form="${id}">
    <label class="label" for="sb-last-${id}">Last action</label>
    <input class="input" id="sb-last-${id}" name="last_action" maxlength="280" required value="${(b && b.last_action) || ""}" placeholder="Asked TD SYNNEX for a quote">
    <label class="label" for="sb-wait-${id}">Waiting on</label>
    <input class="input" id="sb-wait-${id}" name="waiting_on" maxlength="280" required value="${(b && b.waiting_on) || ""}" placeholder="TD SYNNEX quote, or Nothing">
    <label class="label" for="sb-next-${id}">Next step</label>
    <input class="input" id="sb-next-${id}" name="next_step" maxlength="280" value="${(b && b.next_step) || ""}" placeholder="Send the quote to the CO">
    <label class="label" for="sb-due-${id}">Next step due</label>
    <input class="input" id="sb-due-${id}" name="next_step_due" type="date" value="${(b && b.next_step_due) || ""}">
    <button class="btn sm" type="submit">Save</button>
  </form>`;
  if (!b || b.empty) {
    return html`<div class="status-box is-empty" data-status-box="${id}">
      <div class="label">Status ${edit}</div>
      <div class="small muted">No update yet. Whoever works on this contract fills this in.</div>${form}</div>`;
  }
  const who = b.updated_by ? `${b.updated_by} · ${ago(b.updated_at)}` : ago(b.updated_at);
  const flag = b.stale ? html` <span class="badge fit-stale" title="${b.stale_why || ""}">Needs an update</span>` : "";
  const dueTxt = b.next_step_due_display
    ? html` <span class="${b.next_step_overdue ? "warn" : "muted"}">· by ${b.next_step_due_display}${b.next_step_overdue ? " (overdue)" : ""}</span>` : "";
  return html`<div class="status-box${b.stale ? " is-stale" : ""}" data-status-box="${id}">
    <div class="label">Status · ${who}${flag} ${edit}</div>
    ${b.stale && b.stale_why ? html`<div class="small warn">${b.stale_why}.</div>` : ""}
    <div class="sb-line"><span class="sb-k">Last</span> ${b.last_action}</div>
    <div class="sb-line"><span class="sb-k">Waiting on</span> ${b.waiting_on}</div>
    ${b.next_step ? html`<div class="sb-line"><span class="sb-k">Next</span> ${b.next_step}${dueTxt}</div>` : ""}
    ${form}</div>`;
}

/** Wire up the status box's Update button and form inside `el`. */
export function bindStatusBox(el) {
  el.addEventListener("click", (e) => {
    const open = e.target.closest("[data-status-edit]");
    if (!open) return;
    const box = el.querySelector(`[data-status-form="${CSS.escape(open.dataset.statusEdit)}"]`);
    if (box) box.hidden = !box.hidden;
  });
  el.addEventListener("submit", async (e) => {
    const form = e.target.closest("[data-status-form]");
    if (!form) return;
    e.preventDefault();
    const id = form.dataset.statusForm;
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      const body = {
        last_action: form.last_action.value.trim(), waiting_on: form.waiting_on.value.trim(),
        next_step: form.next_step.value.trim() || null, next_step_due: form.next_step_due.value || null,
      };
      const box = await api(`/opportunities/${encodeURIComponent(id)}/status-box`, { method: "PUT", body });
      const holder = form.closest("[data-status-box]");
      if (holder) holder.outerHTML = String(statusBox({ notice_id: id, status_box: box }));
      toast("Status updated.");
    } catch (err) {
      toast(err.message, { error: true });
    } finally { btn.disabled = false; }
  });
}

export function pickCard(o, { actions = true, pursuing = false, status = pursuing } = {}) {
  const tag = bidCallTag(o.fit_bid_emoji, o.fit_bid_label);
  const score = `fit ${o.fit_score != null ? Math.round(o.fit_score) : "—"}`;
  const head = tag ? `${tag} · ${score} · ${o.fit_author || "bot"}` : `${o.fit_author || "bot"} · ${score}`;
  const fitText = o.fit_body && o.fit_body.length > 240 ? o.fit_body.slice(0, 240) + "…" : (o.fit_body || "");
  const stale = o.fit_stale ? html` ${fitStaleBadge(o.fit_stale_why)}` : "";
  const fit = o.fit_body ? html`<div class="fit${o.fit_stale ? " is-stale" : ""}"><div class="label">${head}${stale}</div>${fitText}</div>` : "";
  return html`
  <article class="card pick ${isResearch(o) ? "is-research" : "is-revenue"}${o.sam_cancelled_at ? " is-sam-cancelled" : ""}" data-notice="${o.notice_id}">
    ${scoreRing(o.score, { bucket: o.bucket })}
    <div>
      <a class="title" href="#/opp/${encodeURIComponent(o.notice_id)}">${o.title}</a>
      <div class="agency">${agency(o)}</div>
      <div class="meta">
        ${sideBadge(o)}
        ${fastWinBadge(o)} ${setAsideBadge(o.set_aside_code)}
        <span class="badge track">${trackName(o.track)}</span>
        <span class="badge">${place(o)}</span>
        ${due(o.response_deadline, { long: true, of: o })}
        <span data-label-slot>${labelBadge(o.label)}</span>
        ${waitingBadge(o)}
        ${o.portal_guard ? portalLoginBadge(o.portal_guard, o.portal_guard.hours_left) : ""}
        ${samCancelledBadge(o)}
      </div>
      ${compsLine(o.comps)}
      ${reasonList(topReasons(o.reasons, 3))}
      ${status ? statusBox(o) : fit}
      ${actions ? (pursuing ? pursuingActions(o) : isResearch(o) ? researchActions(o) : quickActions(o)) : ""}
    </div>
  </article>`;
}

/** A bid already being pursued: it ends Won, or as a rejection (Lost, No-bid). */
export function pursuingActions(o) {
  return html`<div class="actions" role="group" aria-label="Outcome">
    ${o.label === "won" ? "" : html`<button class="btn sm primary" data-quick="won" data-id="${o.notice_id}">Won</button>`}
    ${o.label === "bid" ? html`<a class="btn sm" href="#/opp/${encodeURIComponent(o.notice_id)}" title="Opens the bid; Mark submitted is on its page">Mark submitted</a>` : ""}
    ${cancelledAction(o)}
    <button class="btn sm ghost" type="button" data-reject="${o.notice_id}">Lost / drop it</button>
  </div>
  <form class="reject-box" hidden data-reject-form="${o.notice_id}">
    <label class="label" for="rej-${o.notice_id}">Reason</label>
    <select class="input" id="rej-${o.notice_id}" name="reason">
      ${[REJECT_REASONS.find(([k]) => k === "lost"), ...REJECT_REASONS.filter(([k]) => k !== "lost")]
        .map(([k, t]) => html`<option value="${k}">${t}</option>`)}
    </select>
    <label class="label" for="rej-note-${o.notice_id}">Why</label>
    <textarea class="input" id="rej-note-${o.notice_id}" name="note" maxlength="4000" placeholder="What should we remember?"></textarea>
    <button class="btn sm" type="submit">Save</button>
  </form>`;
}

/** Market research: track it (answer it or watch for the solicitation), or reject it. */
export function researchActions(o) {
  return html`<div class="actions" role="group" aria-label="Decision">
    ${o.label === "research" ? "" : html`<button class="btn sm primary" data-quick="research" data-id="${o.notice_id}">Track</button>`}
    ${cancelledAction(o)}
    <button class="btn sm ghost" type="button" data-reject="${o.notice_id}">Reject</button>
  </div>
  ${rejectForm(o)}`;
}

function rejectForm(o) {
  return html`<form class="reject-box" hidden data-reject-form="${o.notice_id}">
    <label class="label" for="rej-${o.notice_id}">Reason</label>
    <select class="input" id="rej-${o.notice_id}" name="reason">
      ${REJECT_REASONS.map(([k, t]) => html`<option value="${k}">${t}</option>`)}
    </select>
    <label class="label" for="rej-note-${o.notice_id}">Why</label>
    <textarea class="input" id="rej-note-${o.notice_id}" name="note" maxlength="4000" placeholder="What should we remember about this pass?"></textarea>
    <button class="btn sm" type="submit">Save rejection</button>
  </form>`;
}

export function quickActions(o) {
  return html`<div class="actions" role="group" aria-label="Decision">
    <button class="btn sm" data-quick="interested" data-id="${o.notice_id}">Interested</button>
    <button class="btn sm primary" data-quick="bid" data-id="${o.notice_id}">Bid</button>
    ${cancelledAction(o)}
    <button class="btn sm ghost" type="button" data-reject="${o.notice_id}">Reject</button>
  </div>
  ${rejectForm(o)}`;
}

/** SAM.gov cancelled it but nobody set the status yet: one tap closes it as Cancelled (not a no-bid). */
function cancelledAction(o) {
  return o.sam_cancelled_at && o.label !== "cancelled"
    ? html`<button class="btn sm" data-quick="cancelled" data-id="${o.notice_id}" title="SAM.gov cancelled this solicitation. Closes it as Cancelled, not as a no-bid.">Mark cancelled</button>`
    : "";
}

/** Wire up [data-quick] buttons inside `el`. */
export function bindQuickActions(el, { onDone } = {}) {
  el.addEventListener("click", (e) => {
    const open = e.target.closest("[data-reject]");
    if (!open) return;
    const box = el.querySelector(`[data-reject-form="${CSS.escape(open.dataset.reject)}"]`);
    if (box) box.hidden = !box.hidden;
  });
  el.addEventListener("submit", async (e) => {
    const form = e.target.closest("[data-reject-form]");
    if (!form) return;
    e.preventDefault();
    const id = form.dataset.rejectForm;
    const label = form.reason.value;
    const note = form.note.value.trim();
    const btn = form.querySelector("button");
    btn.disabled = true;
    try {
      await post(`/opportunities/${encodeURIComponent(id)}/feedback`, { label, note: note || null });
      toast(`Rejected: ${LABELS[label].toLowerCase()}.`);
      const card = form.closest("[data-notice]");
      const slot = card && card.querySelector("[data-label-slot]");
      if (slot) slot.innerHTML = String(labelBadge(label));
      form.hidden = true;
      onDone && onDone(id, label);
    } catch (err) {
      toast(err.message, { error: true });
    } finally { btn.disabled = false; }
  });
  el.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-quick]");
    if (!b) return;
    const label = b.dataset.quick, id = b.dataset.id;
    b.disabled = true;
    try {
      await post(`/opportunities/${encodeURIComponent(id)}/feedback`, { label });
      toast(`Marked ${LABELS[label].toLowerCase()}.`);
      const card = b.closest("[data-notice]");
      const slot = card && card.querySelector("[data-label-slot]");
      if (slot) slot.innerHTML = String(labelBadge(label));
      onDone && onDone(id, label);
    } catch (err) {
      toast(err.message, { error: true });
    } finally { b.disabled = false; }
  });
}

/** Merge runs / alerts / bot actions into one newest-first event list. */
export function timelineEvents(a, { includeIngest } = {}) {
  const ev = [];
  const hasCycles = a.runs.some((r) => r.job === "cycle");
  for (const r of a.runs) {
    if (r.job === "cycle") {
      const lines = describeCycle(r);
      ev.push({ at: r.started_at, kind: r.status === "failed" ? "fail" : "ok",
                what: r.status === "failed" ? "Scan failed" : r.stats && r.stats.digest ? "Scan + morning digest" : "Scan finished",
                detail: lines.join(" · ") });
    } else if (r.job === "digest") {
      ev.push({ at: r.started_at, kind: r.status === "ok" ? "ok" : "fail",
                what: r.status === "ok" ? "Daily digest email sent" : "Daily digest email failed", detail: "" });
    } else if ((includeIngest || !hasCycles) && (r.job === "ingest_bulk" || r.job === "ingest_api")) {
      const s = r.stats || {};
      ev.push({ at: r.started_at, kind: "muted", what: r.job === "ingest_bulk" ? "SAM.gov file check" : "Same-day SAM.gov check",
                detail: r.job === "ingest_bulk" ? (s.reason ? "File unchanged since last scan" : `${s.new || 0} new, ${s.updated || 0} amended postings`)
                  : `${plural(s.requests || 0, "API call")}, ${s.new || 0} new` });
    }
  }
  const groups = new Map();
  for (const n of a.notifications.sent) {
    const key = `${n.channel}|${(n.sent_at || "").slice(0, 16)}`;
    const g = groups.get(key) || { at: n.sent_at, channel: n.channel, titles: [] };
    g.titles.push(n.title || n.notice_id);
    groups.set(key, g);
  }
  for (const g of groups.values()) {
    ev.push({ at: g.at, kind: "ok", what: `${CHANNEL[g.channel] || g.channel} sent`,
              detail: g.titles.length === 1 ? g.titles[0] : `${g.titles.length} matches: ${g.titles.slice(0, 2).join("; ")}${g.titles.length > 2 ? "…" : ""}` });
  }
  for (const f of a.notifications.failed) {
    ev.push({ at: f.failed_at, kind: "fail", what: `${CHANNEL[f.channel] || f.channel} failed`, detail: `${f.title || f.notice_id} — ${f.detail || ""}. Will retry next scan.` });
  }
  for (const f of a.feedback) {
    ev.push({ at: f.created_at, kind: "amber", what: `${f.author} marked ${LABELS[f.label] ? LABELS[f.label].toLowerCase() : f.label}`, detail: f.title, href: `#/opp/${encodeURIComponent(f.notice_id)}` });
  }
  for (const n of a.annotations) {
    const tag = n.kind === "fit_assessment" ? bidCallTag(n.bid_emoji, n.bid_label) : "";
    const whatKind = tag || String(n.kind || "note").replace(/_/g, " ");
    ev.push({ at: n.created_at, kind: "amber", what: `${n.author} added ${whatKind}${n.fit_score != null ? ` (fit ${Math.round(n.fit_score)})` : ""}`, detail: n.title, href: `#/opp/${encodeURIComponent(n.notice_id)}` });
  }
  for (const p of a.proposals) {
    ev.push({ at: p.created_at, kind: "amber", what: `${p.author} proposed a rule change`, detail: p.summary, href: "#/bots" });
  }
  return ev.sort((x, y) => (y.at || "").localeCompare(x.at || ""));
}

export function timeline(events) {
  return html`<ol class="timeline">${events.map((e) => html`
    <li><span class="node ${e.kind === "fail" ? "fail" : e.kind === "muted" ? "muted" : e.kind === "amber" ? "amber" : ""}"></span>
      <div class="when">${fmtWhen(e.at)}</div>
      <div class="what">${e.href ? html`<a href="${e.href}">${e.what}</a>` : e.what}</div>
      ${e.detail ? html`<div class="detail">${e.detail}</div>` : ""}
    </li>`)}</ol>`;
}
