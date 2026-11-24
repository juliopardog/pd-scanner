import { get, patch } from "../api.js";
import { ago, empty, errorBox, fmtWhen, html, labelBadge, mount, plural, skeleton, toast } from "../ui.js";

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
  const tab = ["proposals", "notes", "tuning"].includes(params.tab) ? params.tab : "proposals";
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
      ${[["proposals", `Proposals${pending.length ? ` (${pending.length})` : ""}`], ["notes", "Notes"], ["tuning", "Tuning"]].map(([k, t]) =>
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
      <div class="label">${n.author} · ${n.kind.replace(/_/g, " ")}${n.fit_score != null ? ` · fit ${Math.round(n.fit_score)}` : ""} · ${fmtWhen(n.created_at)}</div>
      <a href="#/opp/${encodeURIComponent(n.notice_id)}" style="display:block;margin-top:6px;font-weight:600">${n.title}</a>
      <div class="desc" style="max-height:220px;margin-top:6px">${n.body}</div></article>`)}</div>`
      : empty("No bot notes in the last 30 days.", "Bots post a fit assessment after each webhook alert (score 55+)."));
  } else {
    const list = (items, why) => items.length ? html`<div class="card flush list">${items.map((t) => html`
      <a class="list-item" href="#/opp/${encodeURIComponent(t.notice_id)}"><div class="grow"><div class="t">${t.title}</div>
      <div class="s">${labelBadge(t.label)} by ${t.author} · scored ${Math.round(t.score)} (${t.bucket.replace("_", " ")})${t.rejected_by ? ` · rejected: ${t.rejected_by.replace(/_/g, " ")}` : ""}${t.note ? ` · “${t.note}”` : ""}</div></div></a>`)}</div>` : empty("None.", why);
    mount(body, html`
      <p class="small muted" style="margin-top:0">Where your labels (or the bots') disagree with the rules. This is what rule proposals should fix.</p>
      <div class="section-head"><h2>Good ones the rules missed</h2><span class="label">${tuning.missed_good_opportunities.length}</span></div>
      ${list(tuning.missed_good_opportunities, "Nothing labeled interested/bid that the rules scored as not useful.")}
      <div class="section-head section"><h2>False alarms</h2><span class="label">${tuning.false_positives.length}</span></div>
      ${list(tuning.false_positives, "Nothing labeled not interested / no-bid that the rules scored as interested.")}`);
  }
}
