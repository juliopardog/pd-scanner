// Approvals (Waiting on Julio): staged work a bot has ready that needs Julio's yes.
// Soonest deadline first. Approve, Hold and Skip only record his decision: nothing
// is sent from here. The bot that owns the item does the send and marks it done.
import { apiUrl, get, patch } from "../api.js";
import { due, empty, errorBox, fmtWhen, html, mount, skeleton, toast } from "../ui.js";

export const ACTION_TYPES = {
  supplier_rfq: "Supplier RFQ", buyer_qa: "Buyer Q&A", rfi_response: "RFI response", oem_outreach: "OEM outreach",
  bid_submission: "Bid submission", vendor_admin: "Vendor admin", other: "Other",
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

/** One staged item. `withLead` shows the lead it belongs to (the Approvals list). */
export function actionBlock(a, { withLead = true } = {}) {
  const [qaCls, qaText] = QA[a.qa_status] || QA.unverified;
  const decide = a.status === "pending" || a.status === "held";
  return html`<div class="needs-item action-item" data-action="${a.id}" data-version="${a.content_version}">
    <div class="row" style="gap:6px;flex-wrap:wrap">
      <span class="badge">${ACTION_TYPES[a.action_type] || a.action_type}</span>
      <span class="badge ${qaCls}" title="${a.qa_note || ""}">${qaText}</span>
      ${a.deadline_at ? due(a.deadline_at, { long: true }) : ""}
      ${a.status !== "pending" ? html`<span class="badge">${STATUS[a.status] || a.status}</span>` : ""}
    </div>
    <strong>${a.title}</strong>
    ${withLead && a.notice_id ? html`<a class="small" href="#/opp/${encodeURIComponent(a.notice_id)}">${a.notice_title || a.notice_id}</a>` : ""}
    <p class="needs-text" style="margin:0">${a.summary}</p>
    ${a.qa_note ? html`<div class="small muted">QA: ${a.qa_note}</div>` : ""}
    ${a.recipients.length ? html`<div class="small"><span class="muted">To:</span> ${a.recipients.join(", ")}</div>` : ""}
    ${uploaded(a)}
    ${a.artifact_paths.length ? html`<div class="small"><span class="muted">${(a.files || []).length ? "Also on the bot's computer:" : "Files (on the bot's computer, not uploaded):"}</span> ${a.artifact_paths.map((p, i) => html`${i ? ", " : ""}<span title="${p}">${fileName(p)}</span>`)}</div>` : ""}
    <div class="label">${a.owner_bot || a.created_by} staged it · ${fmtWhen(a.created_at)}${a.content_version > 1 ? ` · changed ${a.content_version - 1}x` : ""}</div>
    ${a.decision_note ? html`<div class="small"><span class="muted">Your note:</span> ${a.decision_note}</div>` : ""}
    ${a.completion_note ? html`<div class="small"><span class="muted">${a.completed_by} did it:</span> ${a.completion_note}</div>` : ""}
    ${decide ? html`
      <input class="input" name="note" maxlength="2000" placeholder="Note (optional)" aria-label="Note on ${a.title}">
      <div class="needs-actions">
        <button class="btn primary" data-act="approved">Approve</button>
        ${a.status === "held" ? "" : html`<button class="btn" data-act="held">Hold</button>`}
        <button class="btn ghost" data-act="skipped">Skip</button>
      </div>` : ""}
  </div>`;
}

const DONE = { approved: "Approved. The bot will do the send and log it.", held: "On hold.", skipped: "Skipped." };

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

export async function render(el, { params, ctx, isCurrent }) {
  mount(el, html`<div class="section">${skeleton(3)}</div>`);
  const showDone = params.view === "decided";

  async function draw() {
    let data;
    try {
      data = await get("/actions", showDone ? { status: ["approved", "held", "skipped", "completed"] }
                                            : { status: ["pending"] });
    } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
    if (!isCurrent()) return;
    ctx.setApprovals && ctx.setApprovals(data.pending_count);
    const n = data.pending_count;
    mount(el, html`
      <section class="hero" aria-labelledby="appr-h">
        <div class="label primary">Approvals</div>
        <h1 id="appr-h">${n ? `${n} waiting on you` : "All clear"}</h1>
        <p class="summary">Work the bots have ready that needs your yes: RFQs, buyer questions, RFI answers, bid packages.
          Approving sends nothing by itself. The bot that owns it does the send and logs it.</p>
        <div class="row" style="gap:8px;margin-top:12px">
          <a class="btn sm ${showDone ? "ghost" : "primary"}" href="#/approvals">Waiting (${n})</a>
          <a class="btn sm ${showDone ? "primary" : "ghost"}" href="#/approvals?view=decided">Decided</a>
        </div>
      </section>
      <div class="needs-list section">
        ${data.items.length ? data.items.map((a) => html`<article class="card needs-card">${actionBlock(a)}</article>`)
          : showDone ? empty("Nothing decided yet.", "Items you approve, hold or skip show here.")
            : empty("Nothing waiting on you.", "When a bot stages an RFQ, a buyer question or a bid package for your OK, it shows up here.")}
      </div>`);
    bindActionButtons(el.querySelector(".needs-list"), draw);
  }
  await draw();
}
