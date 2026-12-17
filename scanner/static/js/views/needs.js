// Needs Julio: every bot proposal and question waiting on him, soonest deadline
// first. Built for the phone: one card per bid, big buttons, nothing to scroll sideways.
import { get, patch, post } from "../api.js";
import { due, empty, errorBox, fmtWhen, html, LABELS, mount, samCancelledBadge, skeleton, toast } from "../ui.js";

const STATUS = { bid: "BID", no_bid: "NO-BID", research: "RESEARCH", cancelled: "CANCELLED" };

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

function questionBlock(q) {
  return html`<form class="needs-item" data-question="${q.id}">
    <div class="label">${q.by} asks · ${fmtWhen(q.at)}</div>
    <p class="needs-text">${q.q}</p>
    ${q.source_url ? html`<a class="small" href="${q.source_url}" target="_blank" rel="noopener">Source</a>` : ""}
    <textarea class="input" name="answer" required maxlength="4000" rows="2" placeholder="Your answer" aria-label="Answer"></textarea>
    <div class="needs-actions"><button class="btn primary" type="submit">Answer</button></div>
  </form>`;
}

export async function render(el, { ctx, isCurrent }) {
  mount(el, html`<div class="section">${skeleton(3)}</div>`);

  async function draw() {
    let data;
    try { data = await get("/needs-julio"); } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
    if (!isCurrent()) return;
    ctx.setNeeds && ctx.setNeeds(data.counts.proposals + data.counts.questions);
    const c = data.counts;
    mount(el, html`
      <section class="hero" aria-labelledby="needs-h">
        <div class="label primary">Needs Julio</div>
        <h1 id="needs-h">${c.proposals + c.questions ? `${c.proposals + c.questions} waiting` : "All clear"}</h1>
        <p class="summary">${c.proposals} status proposal${c.proposals === 1 ? "" : "s"} and ${c.questions} question${c.questions === 1 ? "" : "s"} from the bots, across ${c.bids} bid${c.bids === 1 ? "" : "s"}. Bots can also move bids themselves.</p>
      </section>
      <div class="needs-list section">
        ${data.items.length ? data.items.map((i) => html`
          <article class="card needs-card">
            <a class="title" href="#/opp/${encodeURIComponent(i.notice_id)}">${i.title}</a>
            <div class="meta">${i.solicitation_number ? html`<span class="badge">${i.solicitation_number}</span>` : ""}
              ${due(i.due)}
              ${i.status ? html`<span class="badge">Now: ${LABELS[i.status.status] || i.status.status}</span>` : html`<span class="badge">Not decided</span>`}
              ${samCancelledBadge(i)}</div>
            ${i.proposals.map(proposalBlock)}
            ${i.questions.map(questionBlock)}
          </article>`) : empty("Nothing waiting on you.", "When a bot proposes a status or asks you something, it shows up here.")}
      </div>`);
    bind(el.querySelector(".needs-list"));   // a fresh element each draw: listeners never stack
  }

  function bind(list) {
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
  await draw();
}
