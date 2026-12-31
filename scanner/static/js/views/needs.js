// Needs the team (was "Needs Julio" until Dec 23): every bot proposal and question waiting on him. Built for the phone:
// one card per bid, big buttons, nothing to scroll sideways.
//
// Under the title is a rundown of what is waiting: how many of each kind, and the
// proposals grouped by status, by bot and by reason, each with its soonest deadline.
// Tapping a group shows just its cards and offers Accept all / Reject all for it.
// Accept all research / bids / no-bids / everything sit at the top. A group decision
// asks first, then decides each proposal exactly as a single Accept would (each one
// gets its own status row and audit row). Nothing is sent outside the scanner.
// The bids that need a real decision (questions, bid proposals) come first.
import { get, patch, post } from "../api.js";
import { due, empty, errorBox, fmtWhen, html, LABELS, mount, plural, samCancelledBadge, skeleton, toast } from "../ui.js";

const STATUS = { bid: "BID", no_bid: "NO-BID", research: "RESEARCH", cancelled: "CANCELLED", interested: "INTERESTED" };
const WORD = { bid: ["bid", "bids"], no_bid: ["no-bid", "no-bids"], research: ["research", "research"],
  cancelled: ["cancelled", "cancelled"] };
// The four buttons Julio asked for (Dec 22), in his order. Dec 25: every bid decision,
// no-bids included, is made here, so Accept all no-bids stays.
const ACCEPT_ALL = [["research", "Accept all research"], ["bid", "Accept all bids"], ["no_bid", "Accept all no-bids"],
  [null, "Accept all"]];

const statusWord = (s, n) => (WORD[s] ? WORD[s][n === 1 ? 0 : 1] : s);
const soonest = (iso) => (iso ? html` · ${due(iso)}` : "");

function proposalBlock(p) {
  return html`<div class="needs-item" data-proposal="${p.id}">
    <div class="label">${p.author} proposes · ${fmtWhen(p.created_at)}</div>
    <div class="needs-status s-${p.status}">${STATUS[p.status] || p.status}</div>
    <p class="needs-text">${p.reason}</p>
    <input class="input" name="note" maxlength="1000" placeholder="Note (optional)" aria-label="Note for ${p.author}">
    <div class="needs-actions">
      <button class="btn primary" data-decide="accept" data-id="${p.id}">Accept</button>
      <button class="btn ghost" data-decide="reject" data-id="${p.id}">Reject</button>
    </div>
  </div>`;
}

/** The note without its own "Partner Finder tried" opening, which the label already says. */
const triedNote = (t) => t.replace(/^partner[\s_-]*finder\s+tried[\s:,.]*/i, "") || t;

function questionBlock(q) {
  return html`<form class="needs-item" data-question="${q.id}">
    <div class="label">${q.by} asks · ${fmtWhen(q.at)}</div>
    <p class="needs-text">${q.q}</p>
    ${q.partner_finder_tried ? html`<p class="small muted">Partner Finder tried: ${triedNote(q.partner_finder_tried)}</p>` : ""}
    ${q.source_url ? html`<a class="small" href="${q.source_url}" target="_blank" rel="noopener">Source</a>` : ""}
    <textarea class="input" name="answer" required maxlength="4000" rows="2" placeholder="Your answer" aria-label="Answer"></textarea>
    <div class="needs-actions"><button class="btn primary" type="submit">Answer</button></div>
  </form>`;
}

/** Every group the rundown shows, keyed "kind:value", with the proposal ids in it. */
function groupsOf(r, items) {
  const g = new Map();
  for (const s of r.by_status) g.set(`status:${s.status}`, { ...s, name: `${s.count} ${statusWord(s.status, s.count)}` });
  for (const b of r.by_bot) g.set(`bot:${b.bot}`, { ...b, name: `${b.bot}: ${b.count}` });
  for (const x of r.by_reason) g.set(`reason:${x.key}`, { ...x, name: x.label });
  const qBids = items.filter((i) => i.questions.length).length;
  if (qBids) g.set("kind:questions", { questions: true, bids: qBids, count: r.kinds.questions, name: plural(r.kinds.questions, "question") });
  return g;
}

function chip(key, text, active) {
  return html`<button class="chip" type="button" data-group="${key}" aria-pressed="${active === key ? "true" : "false"}">${text}</button>`;
}

function rundownBlock(r, active) {
  const k = r.kinds;
  const byStatus = Object.fromEntries(r.by_status.map((s) => [s.status, s]));
  const reasons = r.by_reason.filter((x) => x.count > 1);
  const singles = r.by_reason.filter((x) => x.count === 1).length;
  return html`<section class="card rundown section" aria-label="What is waiting">
    <div class="rundown-kinds">
      ${k.questions ? chip("kind:questions", html`<strong>${plural(k.questions, "question")}</strong> to answer${soonest(k.questions_next_due)}`, active) : ""}
      <span class="rundown-stat"><strong>${plural(k.proposals, "status proposal")}</strong></span>
      ${k.staged ? html`<a class="rundown-stat" href="#/approvals"><strong>${plural(k.staged, "staged item")}</strong> on Approvals${soonest(k.staged_next_due)}</a>` : ""}
    </div>
    ${k.proposals ? html`
      <div class="rundown-accept">
        ${ACCEPT_ALL.map(([s, label]) => {
          const n = s ? (byStatus[s] ? byStatus[s].count : 0) : k.proposals;
          return html`<button class="btn" type="button" data-accept-all="${s || "all"}" ${n ? "" : "disabled"}>${label} (${n})</button>`;
        })}
      </div>
      <div class="rundown-groups">
        <div class="label">By status</div>
        <div class="chips">${r.by_status.map((s) => chip(`status:${s.status}`, html`${s.count} ${statusWord(s.status, s.count)}${soonest(s.next_due)}`, active))}</div>
        ${reasons.length ? html`
          <div class="label">By reason</div>
          <ul class="rundown-reasons">${reasons.map((x) => html`<li>${chip(`reason:${x.key}`,
            html`<strong>${x.count}</strong> ${x.statuses.length === 1 ? statusWord(x.statuses[0], x.count) : "proposals"}: ${x.label}${soonest(x.next_due)}`, active)}</li>`)}</ul>
          ${singles ? html`<div class="small muted">${plural(singles, "other proposal")} with ${singles === 1 ? "its own reason" : "their own reasons"}.</div>` : ""}` : ""}
        <div class="label">By bot</div>
        <div class="chips">${r.by_bot.map((b) => chip(`bot:${b.bot}`, html`${b.bot}: ${b.count}`, active))}</div>
      </div>` : ""}
    <div class="rundown-confirm" hidden></div>
  </section>`;
}

/** The bids to show and, under a proposal group, only that group's proposals. */
function visible(items, group) {
  if (!group) return items.map((i) => ({ ...i, shown: i.proposals, showQuestions: true }));
  if (group.questions) return items.filter((i) => i.questions.length).map((i) => ({ ...i, shown: [], showQuestions: true }));
  const ids = new Set(group.ids);
  return items.map((i) => ({ ...i, shown: i.proposals.filter((p) => ids.has(p.id)), showQuestions: false }))
    .filter((i) => i.shown.length);
}

function filterBar(group) {
  if (!group) return "";
  const n = group.count;
  return html`<div class="card rundown-filter">
    <div><span class="muted">Showing</span> <strong>${group.name}</strong>
      ${group.bids ? html`<span class="muted"> · ${plural(group.bids, "bid")}</span>` : ""}</div>
    <div class="needs-actions">
      ${group.questions ? "" : html`
        <button class="btn primary" type="button" data-group-decide="accept">Accept these ${n}</button>
        <button class="btn ghost" type="button" data-group-decide="reject">Reject these ${n}</button>`}
      <button class="btn ghost" type="button" data-group="">Show all</button>
    </div>
    <div class="rundown-confirm" hidden></div>
  </div>`;
}

export async function render(el, { ctx, isCurrent }) {
  mount(el, html`<div class="section">${skeleton(3)}</div>`);
  let active = "";          // the group being shown, e.g. "reason:spin"; kept across redraws
  let data = null;

  async function draw() {
    try { data = await get("/needs-julio?rundown=true"); } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
    if (!isCurrent()) return;
    ctx.setNeeds && ctx.setNeeds(data.counts.proposals + data.counts.questions);
    paint();
  }

  function paint() {
    const c = data.counts;
    const r = data.rundown;
    const groups = groupsOf(r, data.items);
    if (active && !groups.has(active)) active = "";            // that group was all decided
    const group = active ? groups.get(active) : null;
    const shown = visible(data.items, group);
    mount(el, html`
      <section class="hero" aria-labelledby="needs-h">
        <div class="label primary">Needs the team</div>
        <h1 id="needs-h">${c.proposals + c.questions ? `${c.proposals + c.questions} waiting` : "All clear"}</h1>
        <p class="summary">${c.proposals} status proposal${c.proposals === 1 ? "" : "s"} and ${c.questions} question${c.questions === 1 ? "" : "s"} from the bots, across ${c.bids} bid${c.bids === 1 ? "" : "s"}. Bots can also move bids themselves.</p>
      </section>
      ${c.proposals + c.questions || r.kinds.staged ? rundownBlock(r, active) : ""}
      ${filterBar(group)}
      <div class="needs-list section">
        ${shown.length ? shown.map((i) => html`
          <article class="card needs-card">
            <a class="title" href="#/opp/${encodeURIComponent(i.notice_id)}">${i.title}</a>
            <div class="meta">${i.solicitation_number ? html`<span class="badge">${i.solicitation_number}</span>` : ""}
              ${due(i.due, { of: i })}
              ${i.status ? html`<span class="badge">Now: ${LABELS[i.status.status] || i.status.status}</span>` : html`<span class="badge">Not decided</span>`}
              ${samCancelledBadge(i)}</div>
            ${i.shown.map(proposalBlock)}
            ${i.showQuestions ? i.questions.map(questionBlock) : ""}
          </article>`) : empty("Nothing waiting on you.", "When a bot proposes a status or asks you something, it shows up here.")}
      </div>`);
    bind();                  // fresh elements each paint: listeners never stack
  }

  /** Ask first: how many, what changes, and that each is logged like a single tap. */
  function confirmGroup(box, ids, bids, accept, what) {
    const n = ids.length;
    const verb = accept ? "Accept" : "Reject";
    mount(box, html`
      <p class="needs-text"><strong>${verb} ${plural(n, what[0], what[1])} across ${plural(bids, "bid")}?</strong>
        ${accept ? "Each bid's status becomes what its bot proposed" : "No status changes; the bots are told you said no"},
        and each one is logged as if you had tapped ${verb} on it. Nothing is sent outside the scanner.</p>
      <input class="input" name="group-note" maxlength="1000" placeholder="Note for the bots (optional)" aria-label="Note for the bots">
      <div class="needs-actions">
        <button class="btn ${accept ? "primary" : "danger"}" type="button" data-confirm>${verb} ${n}</button>
        <button class="btn ghost" type="button" data-cancel>Cancel</button>
      </div>`);
    box.hidden = false;
    box.scrollIntoView({ block: "nearest", behavior: "smooth" });
    box.querySelector("[data-cancel]").addEventListener("click", () => { box.hidden = true; mount(box, ""); });
    const go = box.querySelector("[data-confirm]");
    go.addEventListener("click", async () => {
      go.disabled = true;
      const note = box.querySelector("[name=group-note]").value.trim();
      try {
        const out = await post("/status-proposals/decide-many", { decision: accept ? "accept" : "reject", ids, note: note || null });
        const done = out.counts.decided, skip = out.counts.skipped;
        toast(`${accept ? "Accepted" : "Rejected"} ${done}.${skip ? ` ${skip} skipped: already decided, or the notice changed since the bot proposed it.` : ""}`,
          { error: skip > 0 && done === 0 });
        await draw();
      } catch (err) { toast(err.message, { error: true }); go.disabled = false; }
    });
  }

  function bind() {
    const top = el.querySelector(".rundown");
    if (top) {
      top.addEventListener("click", (e) => {
        if (onGroup(e)) return;
        const all = e.target.closest("[data-accept-all]");
        if (!all) return;
        // Ids come from the rundown, which covers every proposal (the list itself is capped).
        const s = all.dataset.acceptAll;
        const r = data.rundown;
        const g = s === "all" ? { ids: r.by_status.flatMap((x) => x.ids), bids: r.kinds.proposal_bids }
          : r.by_status.find((x) => x.status === s);
        const what = s === "all" ? ["proposal", "proposals"] : [`${statusWord(s, 1)} proposal`, `${statusWord(s, 2)} proposals`];
        if (g && g.ids.length) confirmGroup(top.querySelector(".rundown-confirm"), g.ids, g.bids, true, what);
      });
    }
    const bar = el.querySelector(".rundown-filter");
    if (bar) {
      bar.addEventListener("click", (e) => {
        if (onGroup(e)) return;
        const b = e.target.closest("[data-group-decide]");
        if (!b) return;
        const g = groupsOf(data.rundown, data.items).get(active);
        if (g && g.ids) confirmGroup(bar.querySelector(".rundown-confirm"), [...g.ids], g.bids,
          b.dataset.groupDecide === "accept", ["proposal", "proposals"]);
      });
    }
    const list = el.querySelector(".needs-list");
    list.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-decide]");
      if (!b) return;
      const box = b.closest("[data-proposal]");
      const note = box.querySelector("[name=note]").value.trim();
      b.disabled = true;
      try {
        await patch(`/status-proposals/${b.dataset.id}`, { decision: b.dataset.decide, note: note || null });
        toast(b.dataset.decide === "accept" ? "Accepted: it is now the bid's status." : "Rejected.");
        await draw();
      } catch (err) { toast(err.message, { error: true }); b.disabled = false; }
    });
    list.addEventListener("submit", async (e) => {
      const f = e.target.closest("[data-question]");
      if (!f) return;
      e.preventDefault();
      const btn = f.querySelector("button");
      btn.disabled = true;
      try {
        await post(`/facts/${f.dataset.question}/answer`, { answer: f.answer.value.trim() });
        toast("Answered. The bots that asked get it.");
        await draw();
      } catch (err) { toast(err.message, { error: true }); btn.disabled = false; }
    });
  }

  /** A group chip (or Show all) shows just that group, or everything again. */
  function onGroup(e) {
    const b = e.target.closest("[data-group]");
    if (!b) return false;
    const key = b.dataset.group;
    active = key && key !== active ? key : "";
    paint();
    const bar = el.querySelector(".rundown-filter");
    if (bar) bar.scrollIntoView({ block: "nearest", behavior: "smooth" });
    return true;
  }

  await draw();
}
