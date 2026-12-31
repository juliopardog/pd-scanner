// Approvals (Waiting on Julio): staged work a bot has ready that needs Julio's yes.
// Soonest deadline first. Approve, Hold and Skip only record his decision: nothing
// is sent from here. The bot that owns the item does the send and marks it done.
import { apiUrl, get, patch, post } from "../api.js";
import { due, empty, errorBox, fmtWhen, html, mount, skeleton, toast } from "../ui.js";
import { bindSendQueue, loadSendQueue, sendQueueBlock } from "./sendqueue.js";

export const ACTION_TYPES = {
  supplier_rfq: "Supplier RFQ", buyer_qa: "Buyer Q&A", rfi_response: "RFI response", oem_outreach: "OEM outreach",
  bid_submission: "Bid submission", vendor_admin: "Vendor admin", other: "Other",
  status_proposal: "Status proposal",
};
const QA = { pass: ["okb", "QA pass"], warn: ["warnb", "QA warning"], fail: ["fail", "QA fail"], unverified: ["", "QA not checked"] };
const STATUS = { pending: "Waiting on you", approved: "Approved, bot to send", held: "On hold", skipped: "Skipped", completed: "Done" };

function fileName(p) { return String(p).split(/[\\/]/).pop() || p; }

function size(n) {
  if (n == null) return "";
  return n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`;
}

/** Files a bot uploaded to the scanner: open (PDF, text, pictures) or download. */
function uploaded(a) {
  const files = a.files || [];
  if (!files.length) return "";
  const url = (f) => apiUrl(`/actions/${a.id}/files/${f.id}`);
  return html`<ul class="small" style="margin:4px 0;padding-left:18px">${files.map((f) => html`<li>
    <strong>${f.filename}</strong> <span class="muted">${size(f.size_bytes)}</span>
    ${f.preview ? html` · <a href="${url(f)}?inline=true" target="_blank" rel="noopener noreferrer">Open</a>` : ""}
    · <a href="${url(f)}" download>Download</a></li>`)}</ul>`;
}

// Dec 26: a date more than ~10 months out is usually a typo in the notice or in the
// bot's reading of it (the ITSS card said Dec 17, 2027), so the card says to check.
const FAR_DAYS = 300;
const fullET = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", weekday: "short", month: "short",
  day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
/** "Due Mon Dec 28, 2026, 3:00 PM ET" */
const dueET = (iso) => `Due ${fullET.format(new Date(iso)).replace(/^(\w{3}), /, "$1 ")} ET`;

function factRow(label, value) {
  return value ? html`<div class="fact"><span class="muted">${label}</span> <span>${value}</span></div>` : "";
}

/** One staged item as one plain question (Dec 26 layout): who asks, when it's due in
 *  Eastern time, the question, then the lead's own facts (from the lead, not the bot),
 *  and three answers. `withLead` shows the lead it belongs to (the Approvals list). */
export function actionBlock(a, { withLead = true } = {}) {
  const [qaCls, qaText] = QA[a.qa_status] || QA.unverified;
  const decide = a.status === "pending" || a.status === "held";
  const when = a.deadline_at || null;
  const far = when && (new Date(when) - Date.now()) / 864e5 > FAR_DAYS;
  const asker = a.owner_bot || a.created_by;
  return html`<div class="needs-item action-item" data-action="${a.id}" data-version="${a.content_version}">
    <div class="row" style="gap:6px;flex-wrap:wrap;justify-content:space-between">
      <span class="label primary">${asker} asks</span>
      ${when ? html`<span class="small ${far ? "warn" : ""}">${dueET(when)}${far ? "?" : ""}</span>` : ""}
    </div>
    ${far ? html`<p class="small warn" role="note" style="margin:0">This date is almost a year out, which is unusual.
      Check the notice before you decide.</p>` : ""}
    <strong class="needs-text">${a.title}</strong>
    <div class="facts small">
      ${withLead && a.notice_id ? factRow("Contract", html`<a href="#/opp/${encodeURIComponent(a.notice_id)}">${a.notice_title || a.notice_id}</a>`) : ""}
      ${factRow("Agency", a.notice_agency)}
      ${factRow("Solicitation", a.notice_solicitation_number)}
      ${factRow("Type", ACTION_TYPES[a.action_type] || a.action_type)}
    </div>
    <p class="needs-text" style="margin:0">${a.summary}</p>
    <div class="row" style="gap:6px;flex-wrap:wrap">
      <span class="badge ${qaCls}" title="${a.qa_note || ""}">${qaText}</span>
      ${a.status !== "pending" ? html`<span class="badge">${STATUS[a.status] || a.status}</span>` : ""}
    </div>
    ${a.qa_note ? html`<div class="small muted">QA: ${a.qa_note}</div>` : ""}
    ${a.recipients.length ? html`<div class="small"><span class="muted">To:</span> ${a.recipients.join(", ")}</div>` : ""}
    ${uploaded(a)}
    ${a.artifact_paths.length ? html`<div class="small"><span class="muted">${(a.files || []).length ? "Also on the bot's computer:" : "Files (on the bot's computer, not uploaded):"}</span> ${a.artifact_paths.map((p, i) => html`${i ? ", " : ""}<span title="${p}">${fileName(p)}</span>`)}</div>` : ""}
    <div class="label">Asked ${fmtWhen(a.created_at)}${a.content_version > 1 ? ` · changed ${a.content_version - 1}x` : ""}</div>
    ${a.decision_note ? html`<div class="small"><span class="muted">Your note:</span> ${a.decision_note}</div>` : ""}
    ${a.completion_note ? html`<div class="small"><span class="muted">${a.completed_by} did it:</span> ${a.completion_note}</div>` : ""}
    ${decide ? html`
      <input class="input" name="note" maxlength="2000" placeholder="Note (optional)" aria-label="Note on ${a.title}">
      <div class="needs-actions">
        <button class="btn primary" data-act="approved">Yes, go ahead</button>
        <button class="btn ghost" data-act="skipped">Skip it</button>
        ${a.status === "held" ? "" : html`<button class="btn" data-act="held">Ask me later</button>`}
      </div>` : ""}
  </div>`;
}

const DONE = { approved: "Yes recorded. The bot does the work and logs it.", held: "Saved for later.", skipped: "Skipped." };

/** Approve / Hold / Skip buttons inside `box`; `onDone` redraws. One listener per fresh box. */
export function bindActionButtons(box, onDone) {
  box.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-act]");
    if (!b) return;
    const item = b.closest("[data-action]");
    const note = item.querySelector("[name=note]")?.value.trim();
    item.querySelectorAll("[data-act]").forEach((x) => { x.disabled = true; });
    try {
      await patch(`/actions/${item.dataset.action}`, {
        status: b.dataset.act, note: note || null, content_version: Number(item.dataset.version) });
      toast(DONE[b.dataset.act]);
      await onDone();
    } catch (err) {
      toast(err.message, { error: true });
      item.querySelectorAll("[data-act]").forEach((x) => { x.disabled = false; });
      if (err.status === 409) await onDone();     // it changed: show the new version
    }
  });
}

function plural(n, one, many) { return `${n} ${n === 1 ? one : (many || `${one}s`)}`; }

/** Dec 23: group buttons. Approve these takes only items that pass every check;
 *  Clear the no-bid ones archives drafts on dead leads without sending them. */
function bulkBlock(b) {
  if (!b || !b.pending) return "";
  const ok = b.approvable_ids.length, dead = b.dead_ids.length;
  const left = b.left_for_you || [];
  return html`<section class="card section rundown" aria-label="Group actions">
    <div class="row" style="gap:8px;flex-wrap:wrap">
      <button class="btn primary" type="button" data-bulk="approve" ${ok ? "" : "disabled"}>Approve these (${ok})</button>
      <button class="btn" type="button" data-bulk="clear" ${dead ? "" : "disabled"}>Clear the no-bid ones (${dead})</button>
    </div>
    ${left.length ? html`<p class="small muted" style="margin:8px 0 0">Left for you one by one:
      ${left.map((l, i) => html`${i ? ", " : ""}${l.count} ${l.reason}`)}.</p>` : ""}
    <div class="bulk-confirm" hidden></div>
  </section>`;
}

export async function render(el, { params, ctx, isCurrent }) {
  mount(el, html`<div class="section">${skeleton(3)}</div>`);
  const showDone = params.view === "decided";

  async function draw() {
    let data, bulk = null, sendq = null;
    try {
      data = await get("/actions", showDone ? { status: ["approved", "held", "skipped", "completed"] }
                                            : { status: ["pending"] });
      if (!showDone) [bulk, sendq] = await Promise.all([get("/actions/bulk"), loadSendQueue()]);
    } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
    if (!isCurrent()) return;
    ctx.setApprovals && ctx.setApprovals(data.pending_count);
    const n = data.pending_count;
    mount(el, html`
      <section class="hero" aria-labelledby="appr-h">
        <div class="label primary">Approvals</div>
        <h1 id="appr-h">${n ? `${n} ${n === 1 ? "question" : "questions"} for you` : "All clear"}</h1>
        <p class="summary">Only a bot asking the team something lands here. Bid decisions stay on Needs the team.
          Saying yes sends nothing by itself: the bot that asked does the work and logs it.</p>
        <div class="row" style="gap:8px;margin-top:12px">
          <a class="btn sm ${showDone ? "ghost" : "primary"}" href="#/approvals">Waiting (${n})</a>
          <a class="btn sm ${showDone ? "primary" : "ghost"}" href="#/approvals?view=decided">Decided</a>
        </div>
      </section>
      ${showDone ? "" : sendQueueBlock(sendq)}
      ${showDone ? "" : bulkBlock(bulk)}
      <div class="needs-list section">
        ${data.items.length ? data.items.map((a) => html`<article class="card needs-card">${actionBlock(a)}</article>`)
          : showDone ? empty("Nothing decided yet.", "Items you approve, hold or skip show here.")
            : empty("Nothing waiting on you.", "When a bot stages an RFQ, a buyer question or a bid package for your OK, it shows up here.")}
      </div>`);
    bindActionButtons(el.querySelector(".needs-list"), draw);
    bindBulk(el.querySelector(".rundown"), bulk);
    bindSendQueue(el.querySelector("#send-queue"), sendq, draw);
  }

  function bindBulk(top, b) {
    if (!top || !b) return;
    top.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-bulk]");
      if (!btn) return;
      const approve = btn.dataset.bulk === "approve";
      const n = approve ? b.approvable_ids.length : b.dead_ids.length;
      const box = top.querySelector(".bulk-confirm");
      mount(box, html`
        <p class="needs-text"><strong>${approve ? `Approve ${plural(n, "item")}?` : `Clear ${plural(n, "item")} on no-bid leads?`}</strong>
          ${approve ? "Each is approved as if you had tapped Approve on it, and the bot that owns it does the send and logs it. Items with no email, past due, QA not checked or on a dead lead are not included."
                    : "They are archived without being sent. Each keeps its history, and nothing goes to anyone."}</p>
        ${approve ? html`<input class="input" name="bulk-note" maxlength="2000" placeholder="Note for the bots (optional)" aria-label="Note for the bots">` : ""}
        <div class="needs-actions">
          <button class="btn ${approve ? "primary" : "danger"}" type="button" data-go>${approve ? "Approve" : "Clear"} ${n}</button>
          <button class="btn ghost" type="button" data-cancel>Cancel</button>
        </div>`);
      box.hidden = false;
      box.querySelector("[data-cancel]").addEventListener("click", () => { box.hidden = true; mount(box, ""); });
      const go = box.querySelector("[data-go]");
      go.addEventListener("click", async () => {
        go.disabled = true;
        try {
          if (approve) {
            const note = box.querySelector("[name=bulk-note]").value.trim();
            const out = await post("/actions/approve-many", { ids: b.approvable_ids, note: note || null });
            const done = out.counts.decided, skip = out.counts.skipped;
            toast(`Approved ${done}.${skip ? ` ${skip} left for you: they changed or no longer pass the checks.` : ""}`,
              { error: skip > 0 && done === 0 });
          } else {
            const out = await post("/actions/clear-dead", {});
            toast(`Cleared ${out.counts.cleared} without sending.`);
          }
          await draw();
        } catch (err) { toast(err.message, { error: true }); go.disabled = false; }
      });
    });
  }
  await draw();
}
