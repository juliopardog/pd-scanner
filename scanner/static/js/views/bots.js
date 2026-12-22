import { get, patch, post } from "../api.js";
import { ago, empty, errorBox, fmtWhen, html, labelBadge, mount, noteBody, noteLabel, plural, skeleton, staleNoteBadge, toast } from "../ui.js";

function proposalCard(p) {
  const decided = p.status !== "pending";
  const current = Object.entries(p.current_values || {});
  return html`<article class="card" data-proposal="${p.id}">
    <div class="row" style="justify-content:space-between">
      <div class="label">${p.author} · ${fmtWhen(p.created_at)} · #${p.id}</div>
      <span class="badge ${p.status === "accepted" ? "okb" : p.status === "rejected" ? "" : "label-interested"}">${p.status}</span>
    </div>
    <p style="margin:8px 0 0;font-weight:600">${p.summary}</p>
    ${p.evidence && p.evidence.length ? html`<div class="small muted" style="margin-top:6px">Based on: ${p.evidence.map((id, i) => html`${i ? ", " : ""}<a href="#/opp/${encodeURIComponent(id)}">${id.slice(0, 8)}…</a>`)}</div>` : ""}
    <div class="label" style="margin-top:12px">Edit to make in ${p.profile_file}</div>
    <pre class="code">${p.yaml}</pre>
    ${current.length ? html`<div class="small muted" style="margin-top:6px">Today: ${current.map(([k, v], i) => html`${i ? "; " : ""}<code>${k}</code> = ${v === null || v === undefined ? "not set" : JSON.stringify(v)}`)}</div>` : ""}
    ${decided ? html`<div class="note" style="margin-top:12px">
        ${p.status === "accepted"
          ? html`<strong>Accepted — apply in profile.</strong> The scanner does not change its own rules: edit <code>${p.profile_file}</code> as shown above (on the laptop: <code>~/sam-scanner/${p.profile_file}</code>), then rescore.`
          : html`<strong>Rejected.</strong>`}
        ${p.review ? html`<br>${p.review.reviewer}, ${fmtWhen(p.review.decided_at)}${p.review.note ? html` — “${p.review.note}”` : ""}` : ""}</div>`
      : html`<div class="field" style="margin-top:12px"><label class="label" for="pn-${p.id}">Note (optional)</label>
        <input class="input" id="pn-${p.id}" maxlength="4000" placeholder="Why accept or reject?"></div>
        <div class="actions"><button class="btn primary sm" data-decide="accepted">Accept</button><button class="btn danger sm" data-decide="rejected">Reject</button></div>`}
  </article>`;
}

export async function render(el, { params, ctx, isCurrent }) {
  const tab = ["proposals", "notes", "tuning", "jev"].includes(params.tab) ? params.tab : "proposals";
  mount(el, skeleton(3));
  const since = new Date(Date.now() - 30 * 864e5).toISOString();
  let bots, props, act, tuning;
  try {
    [bots, props, act, tuning] = await Promise.all([
      get("/bots"), get("/proposals", { status: "all" }), get("/activity", { since }), get("/tuning/pardo-digital"),
    ]);
  } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
  if (!isCurrent()) return;
  ctx.setPending(bots.pending_proposals);
  const pending = props.filter((p) => p.status === "pending");
  const decided = props.filter((p) => p.status !== "pending");
  const authors = bots.authors.filter((a) => a.is_bot || a.name !== ctx.state.user);

  mount(el, html`
    <div class="page-head"><div><div class="label primary">05 / Bots</div><h1>Bots</h1></div>
      <p class="small muted" style="margin:0;max-width:460px">Your Grok bots read matches, add notes and suggest rule changes. They can't change the rules — you decide here, then edit the profile file.</p></div>
    <div class="kpis" style="grid-template-columns:repeat(auto-fit,minmax(200px,1fr));margin-top:0">
      ${authors.map((a) => html`<div class="kpi"><div class="label">${a.name}${a.is_bot ? "" : " (person)"}</div>
        <div class="value">${a.annotations + a.feedback + a.proposals}</div>
        <div class="sub">${plural(a.annotations, "note")} · ${plural(a.feedback, "label")} · ${plural(a.proposals, "proposal")}<br>${a.last_active ? `last active ${ago(a.last_active)}` : "no activity yet"}</div></div>`)}
    </div>
    <div class="tabs section" role="tablist">
      ${[["proposals", `Proposals${pending.length ? ` (${pending.length})` : ""}`], ["notes", "Notes"], ["tuning", "Tuning"], ["jev", "Jev"]].map(([k, t]) =>
        html`<button role="tab" aria-selected="${k === tab}" data-tab="${k}">${t}</button>`)}
    </div>
    <div id="tab"></div>`);
  el.querySelector(".tabs").addEventListener("click", (e) => { const b = e.target.closest("[data-tab]"); if (b) location.hash = `#/bots?tab=${b.dataset.tab}`; });
  const body = el.querySelector("#tab");

  if (tab === "proposals") {
    mount(body, html`
      <div class="note" style="margin-bottom:16px"><strong>How this works:</strong> accepting records your decision and shows the exact YAML edit. Applying it is a manual step: edit the profile file, and the next scan rescores everything.</div>
      <div class="section-head"><h2>Waiting for you</h2><span class="label">${pending.length}</span></div>
      <div class="stack">${pending.length ? pending.map(proposalCard) : empty("No proposals waiting.", "When a bot spots a rule that keeps misfiring, its suggested change shows up here.")}</div>
      ${decided.length ? html`<div class="section-head section"><h2>Decided</h2><span class="label">${decided.length}</span></div><div class="stack">${decided.map(proposalCard)}</div>` : ""}`);
    body.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-decide]"); if (!b) return;
      const card = b.closest("[data-proposal]"), id = card.dataset.proposal;
      const note = card.querySelector("input")?.value.trim() || null;
      b.disabled = true;
      try {
        const out = await patch(`/proposals/${id}`, { status: b.dataset.decide, note });
        card.outerHTML = String(proposalCard(out));
        toast(out.status === "accepted" ? "Accepted. Now apply the edit in the profile file." : "Rejected.");
        ctx.setPending(Math.max(0, ctx.state.pendingProposals - 1));
      } catch (err) { toast(err.message, { error: true }); b.disabled = false; }
    });
  } else if (tab === "notes") {
    const notes = act.annotations;
    mount(body, notes.length ? html`<div class="stack">${notes.map((n) => html`<article class="card">
      <div class="label">${noteLabel(n, { author: true, when: true })} ${staleNoteBadge(n)}</div>
      ${n.stale && n.stale_why ? html`<div class="small muted">${n.stale_why}</div>` : ""}
      <a href="#/opp/${encodeURIComponent(n.notice_id)}" style="display:block;margin-top:6px;font-weight:600">${n.title}</a>
      <div class="desc" style="max-height:220px;margin-top:6px">${noteBody(n)}</div></article>`)}</div>`
      : empty("No bot notes in the last 30 days.", "Bots post a fit assessment after each webhook alert (score 55+)."));
  } else if (tab === "jev") {
    mount(body, skeleton(2));
    let j;
    try { j = await get("/jev"); } catch (err) { if (isCurrent()) mount(body, errorBox(err)); return; }
    if (!isCurrent()) return;
    const pct = (v) => (v == null ? "—" : `${Math.round(v * 100)}%`);
    const row = (t) => html`<a class="list-item" href="#/opp/${encodeURIComponent(t.notice_id)}"><div class="grow"><div class="t">${t.title}</div>
      <div class="s">Jev fit <strong>${Math.round(t.fit)}</strong> · ${t.line || "?"} · flooring main ${pct(t.flooring_main)} · remote IT ${pct(t.it_remote)}
      · rules: ${Math.round(t.score)} (${t.bucket.replace("_", " ")})${t.rejected_by ? `, ${t.rejected_by.replace(/_/g, " ")}` : ""}
      · ${t.set_aside_code || ""} ${t.pop_state || ""}${t.label ? html` · ${labelBadge(t.label)}` : ""}</div></div></a>`;
    const list = (items, why) => items.length ? html`<div class="card flush list">${items.map(row)}</div>` : empty("None right now.", why);
    const L = j.labels;
    const cost = "$" + j.est_cost_30d_usd.toFixed(2);
    mount(body, html`
      <div class="note" style="margin-bottom:16px"><strong>Jev is ${j.mode === "active" ? "active" : "in test mode"}${j.enabled ? "" : " (off: no JEV_API_KEY)"}.</strong>
        Jev rates every open notice's fit for Pardo (0–100, re-rated after its documents are read) and answers "is flooring the main work?" and "remote-capable IT?".
        ${j.mode === "active"
          ? "Fit 75+ raises a notice to Interested (and alerts you); under 25 drops a keyword match; remote IT listed out of state is allowed. Label notices so we can keep checking it."
          : "Its answers are shown, not used in scores or alerts yet. Label notices as you go; that's how we'll judge it."}</div>
      <div class="kpis" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr));margin-top:0">
        <div class="kpi"><div class="label">Notices assessed</div><div class="value">${j.assessed}</div><div class="sub">${j.errors ? plural(j.errors, "error") : "no errors"} · ${j.model}</div></div>
        <div class="kpi"><div class="label">Cost, last 30 days</div><div class="value">${cost}</div><div class="sub">${j.input_tokens_30d.toLocaleString()} tokens</div></div>
        <div class="kpi"><div class="label">Your labels vs Jev</div><div class="value">${L.count}</div>
          <div class="sub">${L.count ? `avg fit ${L.avg_fit_when_interested ?? "—"} on ones you liked, ${L.avg_fit_when_not ?? "—"} on ones you didn't` : "label notices to compare"}</div></div>
      </div>
      <div class="section-head section"><h2>Rules said no, Jev says yes</h2><span class="label">${j.rescues.length}</span></div>
      ${list(j.rescues, "No rejected notice that Jev rates 60+.")}
      <div class="section-head section"><h2>Rules said yes, Jev doubts it</h2><span class="label">${j.doubts.length}</span></div>
      ${list(j.doubts, "No current match that Jev rates under 40.")}
      ${menuSection(j.menu, list)}`);
  } else {
    const list = (items, why) => items.length ? html`<div class="card flush list">${items.map((t) => html`
      <a class="list-item" href="#/opp/${encodeURIComponent(t.notice_id)}"><div class="grow"><div class="t">${t.title}</div>
      <div class="s">${labelBadge(t.label)} by ${t.author} · rules alone: ${Math.round(t.rules_score ?? t.score)} (${(t.rules_bucket || t.bucket).replace("_", " ")})${(t.rules_rejected_by ?? t.rejected_by) ? ` · rejected: ${(t.rules_rejected_by ?? t.rejected_by).replace(/_/g, " ")}` : ""}${t.note ? ` · “${t.note}”` : ""}</div></div></a>`)}</div>` : empty("None.", why);
    const props = tuning.proposals || [];
    mount(body, html`
      <div class="section-head"><h2>Weight proposals</h2><span class="label">${props.length}</span></div>
      <p class="small muted" style="margin-top:0">Built from your labels each time this page opens. Accepting records your decision; the profile change itself comes as a pull request, so scoring never changes on its own.</p>
      ${props.length ? html`<div class="card flush list">${props.map((p) => html`<div class="list-item" data-prop="${p.key}">
        <div class="grow"><div class="t">${p.text}${p.new_this_week ? html` <span class="badge warnb">${p.new_this_week} new this week</span>` : ""}${p.decision === "accepted" ? html` <span class="badge okb">Accepted, waiting for a profile change</span>` : ""}</div>
          <div class="s">${(p.lanes || []).length ? `Lane ${p.lanes.join(", ")} · ` : ""}${(p.examples || []).map((e, i) => html`${i ? ", " : ""}<a href="#/opp/${encodeURIComponent(e.notice_id)}">${e.title || e.notice_id}</a>`)}</div></div>
        ${p.decision === "accepted" ? "" : html`<button class="btn sm" data-decide="accepted">Accept</button> <button class="btn ghost sm" data-decide="dismissed">Dismiss</button>`}
      </div>`)}</div>` : empty("No proposals.", "One appears once at least 3 labelled leads point the same way.")}
      <p class="small muted section">Where your labels (or the bots') disagree with what the rules alone would say, before any label keeps a lead in view. This is what rule proposals should fix.</p>
      <div class="section-head"><h2>Good ones the rules missed</h2><span class="label">${tuning.missed_good_opportunities.length}</span></div>
      ${list(tuning.missed_good_opportunities, "Nothing labeled interested/bid that the rules scored as not useful.")}
      <div class="section-head section"><h2>False alarms</h2><span class="label">${tuning.false_positives.length}</span></div>
      ${list(tuning.false_positives, "Nothing labeled not interested / no-bid that the rules scored as interested.")}
      <div class="section-head section"><h2>Marked for research</h2><span class="label">${(tuning.research || []).length}</span></div>
      ${list(tuning.research || [], "Nothing labeled research.")}`);
    body.querySelectorAll("[data-decide]").forEach((b) => b.addEventListener("click", async () => {
      const row = b.closest("[data-prop]");
      row.querySelectorAll("button").forEach((x) => { x.disabled = true; });
      try {
        await post(`/tuning/pardo-digital/proposals/${row.dataset.prop}`, { decision: b.dataset.decide });
        toast(b.dataset.decide === "accepted" ? "Accepted. The profile change comes as a pull request." : "Dismissed.");
        if (b.dataset.decide === "dismissed") row.remove();
        else row.querySelectorAll("button").forEach((x) => x.remove());
      } catch (err) {
        toast(err.message, { error: true });
        row.querySelectorAll("button").forEach((x) => { x.disabled = false; });
      }
    }));
  }
}

/** Menu with abstain (test mode): Jev's lane picks, how sure it was, and the
 *  notices it isn't sure about once the cutoffs are set. Nothing moves. */
function menuSection(m, list) {
  if (!m || !m.enabled) return "";
  const counts = (o) => Object.entries(o || {}).map(([k, v]) => `${k.replace("_", " ")} ${v}`).join(" · ") || "—";
  const cut = m.cutoffs || {};
  const set = cut.abstain_below != null || cut.abstain_margin != null;
  return html`
    <div class="section-head section"><h2>Jev's lane pick (test mode)</h2><span class="label">${m.picked}</span></div>
    <div class="note">Jev also picks a lane: bid, watch, research or no-bid. Nothing moves on it yet.
      ${set ? "Notices it isn't sure about are listed below." : "The cutoffs for \"Jev isn't sure\" are not set yet; the spread below shows where to set them."}</div>
    <div class="kpis" style="grid-template-columns:repeat(auto-fit,minmax(220px,1fr))">
      <div class="kpi"><div class="label">Lanes</div><div class="sub">${counts(m.lanes)}</div></div>
      <div class="kpi"><div class="label">How sure (confidence)</div><div class="sub">${counts(m.confidence)}</div></div>
      <div class="kpi"><div class="label">Gap to 2nd lane</div><div class="sub">${counts(m.margin)}</div></div>
    </div>
    ${set ? html`<div class="section-head section"><h2>Needs you: Jev isn't sure</h2><span class="label">${m.needs_you.length}</span></div>
      ${list(m.needs_you, "Jev is sure about every open notice you haven't labeled.")}` : ""}`;
}
