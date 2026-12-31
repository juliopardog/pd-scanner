import { get, post } from "../api.js";
import { agency, due, empty, errorBox, html, LABELS, linecardBadges, mount, nmrBadge, originBadge, samCancelledBadge, skeleton, toast, trapBadges } from "../ui.js";
import { compsLine } from "./awardintel.js";

const COLS = [
  ["interested", "Interested", "Worth pursuing. Decide bid / no-bid."],
  ["bid", "Bid", "You're preparing or submitted a bid."],
  ["won", "Won", ""],
  ["lost", "Lost", ""],
  ["no_bid", "No-bid", "Looked at it and passed."],
  ["cancelled", "Cancelled", "The agency cancelled the solicitation on SAM.gov."],
];

function card(o) {
  return html`<article class="kcard" draggable="true" data-id="${o.notice_id}" data-label="${o.label}">
    <a class="t" href="#/opp/${encodeURIComponent(o.notice_id)}">${o.title}</a>
    <div class="small muted" style="margin-top:3px">${agency(o)} ${originBadge(o)} ${nmrBadge(o)} ${trapBadges(o.traps)} ${linecardBadges(o.linecard)}</div>
    ${o.sam_cancelled_at && o.label !== "cancelled" ? html`<div style="margin-top:6px">${samCancelledBadge(o)}</div>` : ""}
    ${compsLine(o.comps)}
    <div class="row" style="margin-top:8px;justify-content:space-between">${due(o.response_deadline, { of: o })}<span class="label tabular">score ${Math.round(o.score)}</span></div>
    <label class="sr-only" for="mv-${o.notice_id}">Move to</label>
    <select class="input" id="mv-${o.notice_id}" data-move="${o.notice_id}">
      <option value="">Move to…</option>
      ${COLS.filter(([k]) => k !== o.label).map(([k, t]) => html`<option value="${k}">${t}</option>`)}
      <option value="not_interested">Not interested (remove)</option>
    </select>
  </article>`;
}

export async function render(el, { isCurrent }) {
  mount(el, html`<div class="page-head"><div><div class="label primary">03 / Pipeline</div><h1>Pipeline</h1></div>
    <p class="small muted" style="margin:0;max-width:440px">Everything you've labeled, soonest deadline first. Drag a card or use “Move to” — each move is saved as a decision.</p></div>
    <div id="board">${skeleton(2)}</div>`);
  const board = el.querySelector("#board");

  async function load() {
    let data;
    try {
      data = await get("/opportunities", { labels: COLS.map(([k]) => k), bucket: ["interested", "maybe", "not_useful"],
                                           open_only: "false", sort: "deadline", limit: 500 });
    } catch (err) { if (isCurrent()) mount(board, errorBox(err)); return; }
    if (!isCurrent()) return;
    const by = Object.fromEntries(COLS.map(([k]) => [k, []]));
    for (const o of data.items) (by[o.label] || []).push(o);
    mount(board, html`<div class="kanban">${COLS.map(([k, t, hint]) => html`
      <section class="col" data-col="${k}" aria-label="${t}">
        <div class="col-head"><h3>${t}</h3><span class="label tabular">${by[k].length}</span></div>
        <div class="col-body">${by[k].length ? by[k].map(card) : html`<p class="small muted" style="margin:6px 4px">${hint || "Nothing here yet."}</p>`}</div>
      </section>`)}</div>
      ${data.items.length ? "" : html`<div class="section">${empty("Your pipeline is empty.", "Open a notice and press Interested or Bid — it lands here, sorted by deadline.")}</div>`}`);
  }

  async function move(id, label) {
    try {
      await post(`/opportunities/${encodeURIComponent(id)}/feedback`, { label });
      toast(`Moved to ${LABELS[label]}.`);
      load();
    } catch (err) { toast(err.message, { error: true }); }
  }

  board.addEventListener("change", (e) => {
    const s = e.target.closest("[data-move]");
    if (s && s.value) move(s.dataset.move, s.value);
  });
  let dragId = null;
  board.addEventListener("dragstart", (e) => {
    const c = e.target.closest(".kcard"); if (!c) return;
    dragId = c.dataset.id; e.dataTransfer.setData("text/plain", dragId); e.dataTransfer.effectAllowed = "move";
  });
  board.addEventListener("dragover", (e) => {
    const col = e.target.closest("[data-col]"); if (!col || !dragId) return;
    e.preventDefault();
    board.querySelectorAll(".col.drop").forEach((c) => c !== col && c.classList.remove("drop"));
    col.classList.add("drop");
  });
  board.addEventListener("dragleave", (e) => {
    const col = e.target.closest("[data-col]"); if (col && !col.contains(e.relatedTarget)) col.classList.remove("drop");
  });
  board.addEventListener("drop", (e) => {
    const col = e.target.closest("[data-col]"); if (!col || !dragId) return;
    e.preventDefault(); col.classList.remove("drop");
    const card = board.querySelector(`.kcard[data-id="${CSS.escape(dragId)}"]`);
    if (card && card.dataset.label !== col.dataset.col) move(dragId, col.dataset.col);
    dragId = null;
  });
  load();
}
