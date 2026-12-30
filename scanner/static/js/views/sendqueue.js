// Dec 30: emails ready to send. Only Julio (his own login) approves, or Geoffrey on his
// word. An approved email waits for Undo and business hours unless he picks Send now, and
// is checked again right before it's sent. Each draft shows what to look at (flags) and,
// when a bot wanted to send it as a small reply, why it came here instead. Small replies
// already waiting to go show below with Undo.
import { get, post } from "../api.js";
import { fmtFull, fmtWhen, html, mount, toast } from "../ui.js";

const MODE_NOTE = {
  off: "Sending is off on the scanner. Ready drafts still go to your mailbox at 4 AM.",
  dry_run: "Dry run: approving sends nothing. The scanner logs what it would have sent, and the 4 AM drop still runs.",
};

function sizeText(n) { return n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round((n || 0) / 1024))} KB`; }

/** What to look at before approving, and why a small reply came here. Never blocks. */
function reasonsBlock(x) {
  const asked = x.lane_reasons || [];
  const seen = new Set(asked.map((r) => r.code + r.reason));
  const flags = (x.flags || []).filter((r) => !seen.has(r.code + r.reason));
  if (!asked.length && !flags.length) return "";
  const list = (rows) => rows.map((r) => html`<li${r.urgent ? html` class="danger"` : ""}>${r.reason}</li>`);
  return html`${x.urgent ? html`<div class="small danger"><strong>Urgent: they asked whether we're AI. Only you answer this one.</strong></div>` : ""}
    ${asked.length ? html`<div class="small"><span class="muted">Needs your OK because:</span><ul style="margin:4px 0 0;padding-left:18px">${list(asked)}</ul></div>` : ""}
    ${flags.length ? html`<div class="small"><span class="muted">Worth a look:</span><ul style="margin:4px 0 0;padding-left:18px">${list(flags)}</ul></div>` : ""}`;
}

function readyItem(x) {
  const blocked = !!x.cannot_send;
  return html`<div class="needs-item" data-send="${x.id}" data-hash="${x.hash}">
    <label class="row" style="gap:8px;align-items:flex-start">
      <input type="checkbox" name="pick" ${blocked ? "disabled" : x.urgent ? "" : "checked"} aria-label="Send ${x.subject || "this email"}">
      <span><strong>${x.subject || "(no subject)"}</strong><br>
        <span class="small"><span class="muted">Contract:</span> <a href="#/opp/${encodeURIComponent(x.notice_id)}">${x.solicitation_number || x.lead_title || x.notice_id}</a></span></span>
    </label>
    <div class="small"><span class="muted">To:</span> ${(x.to_addrs || []).join(", ")}${(x.cc_addrs || []).length ? html` · <span class="muted">Cc:</span> ${x.cc_addrs.join(", ")}` : ""}</div>
    ${(x.files || []).length ? html`<div class="small"><span class="muted">Files:</span> ${x.files.map((f, i) => html`${i ? ", " : ""}${f.filename} (${sizeText(f.size_bytes)})`)}</div>` : ""}
    ${x.gmail_thread_id ? html`<div class="small muted">Reply in an existing email thread</div>` : ""}
    <details><summary class="small">Read it</summary><pre class="small" style="white-space:pre-wrap;margin:6px 0 0">${x.body || ""}</pre></details>
    <div class="label">${x.created_by} wrote it${x.ready_by && x.ready_by !== x.created_by ? ` · ${x.ready_by} marked it ready` : ""} · ${fmtWhen(x.ready_at || x.updated_at)}${x.expires_at ? ` · expires ${fmtFull(x.expires_at)} ET` : ""}</div>
    ${reasonsBlock(x)}
    ${blocked ? html`<div class="small warn">Can't go yet: ${x.cannot_send}</div>`
      : html`<div class="needs-actions"><button class="btn sm" type="button" data-send-now>Send now</button></div>
        <div class="now-confirm" hidden></div>`}
  </div>`;
}

function waitingItem(s) {
  const going = s.state === "sending";
  return html`<div class="needs-item" data-wait="${s.draft_id}">
    <strong>${s.subject || "(no subject)"}</strong>
    <div class="small"><span class="muted">To:</span> ${[...(s.recipients?.to || []), ...(s.recipients?.cc || [])].join(", ")}</div>
    <div class="label">${s.dry_run ? "Dry run · " : ""}${s.lane ? s.approved_by_name : `approved by ${s.approved_by_name || s.approved_by}`} · ${going ? "going out now" : `goes ${fmtFull(s.send_after)} ET`}</div>
    ${going ? "" : html`<div class="needs-actions"><button class="btn" type="button" data-undo>Undo</button></div>`}
  </div>`;
}

/** The send queue block, or "" when sending is off and nothing waits. */
export function sendQueueBlock(q) {
  if (!q) return "";
  const ready = q.ready || [], waiting = q.waiting || [], stuck = q.stuck || [];
  if (q.mode === "off" && !waiting.length) return "";
  const note = q.mode === "live" && !q.switch.on ? "Sending is switched off (Settings). Approving waits until you turn it on."
    : MODE_NOTE[q.mode] || "";
  return html`<section class="card section" id="send-queue" aria-labelledby="sq-h">
    <div class="section-head"><h2 id="sq-h">Emails ready to send</h2><span class="label">${ready.length}</span></div>
    ${note ? html`<p class="small muted" style="margin:0 0 8px">${note}</p>` : ""}
    <p class="small muted" style="margin:0 0 8px">Untick any you don't want. Each one waits ${q.hold_minutes} minutes so you can Undo,
      goes out on business days ${q.send_hours} Eastern from julio@pardodigital.com, and is checked again right before it's sent.
      ${q.today} of ${q.daily_cap} for today so far.</p>
    ${stuck.length ? html`<p class="small warn">${stuck.length} email${stuck.length === 1 ? "" : "s"} stopped mid-send. Check your Sent folder before approving ${stuck.length === 1 ? "it" : "them"} again.</p>` : ""}
    ${ready.length ? html`<div class="stack">${ready.map(readyItem)}</div>
      <div class="needs-actions" style="margin-top:10px"><button class="btn primary" type="button" data-send-go>Send selected</button></div>
      <div class="send-confirm" hidden></div>`
      : html`<p class="small muted" style="margin:0">Nothing ready to send.</p>`}
    ${waiting.length ? html`<h3 class="small" style="margin:14px 0 6px">Waiting to go out</h3><div class="stack">${waiting.map(waitingItem)}</div>` : ""}
  </section>`;
}

export async function loadSendQueue() {
  try { return await get("/drafts/send-queue"); } catch { return null; }
}

/** Send one right away: no Undo, any hour. One confirm that says so and names who gets it. */
function askSendNow(item, q, onDone) {
  const x = (q.ready || []).find((r) => String(r.id) === item.dataset.send);
  const conf = item.querySelector(".now-confirm");
  mount(conf, html`<p class="small" style="margin:6px 0"><strong>Send it now to ${[...(x.to_addrs || []), ...(x.cc_addrs || [])].join(", ")}?</strong>
      It goes out within a minute, at any hour, and you can't undo it.</p>
    <div class="needs-actions"><button class="btn primary sm" type="button" data-now-yes>Yes, send now</button>
      <button class="btn ghost sm" type="button" data-now-no>Cancel</button></div>`);
  conf.hidden = false;
  conf.querySelector("[data-now-no]").addEventListener("click", () => { conf.hidden = true; mount(conf, ""); });
  conf.querySelector("[data-now-yes]").addEventListener("click", async (ev) => {
    ev.target.disabled = true;
    try {
      const out = await post(`/drafts/${x.id}/approve-send`, { hash: item.dataset.hash, send_now: true });
      toast(out.dry_run ? "Approved. Dry run: nothing is sent." : "Approved. It's going out now.");
    } catch (err) { toast(err.message, { error: true }); }
    await onDone();
  });
}

/** Send selected (with one confirm that lists every recipient) and Undo. */
export function bindSendQueue(box, q, onDone) {
  if (!box || !q) return;
  box.addEventListener("click", async (e) => {
    const now = e.target.closest("[data-send-now]");
    if (now) { askSendNow(now.closest("[data-send]"), q, onDone); return; }
    const undo = e.target.closest("[data-undo]");
    if (undo) {
      undo.disabled = true;
      try { await post(`/drafts/${undo.closest("[data-wait]").dataset.wait}/undo-send`); toast("Undone. It's back with the ready drafts."); }
      catch (err) { toast(err.message, { error: true }); }
      await onDone();
      return;
    }
    if (e.target.closest("[data-send-go]")) {
      const picked = [...box.querySelectorAll("[data-send]")].filter((n) => n.querySelector("[name=pick]")?.checked);
      if (!picked.length) { toast("Tick at least one email.", { error: true }); return; }
      const byId = Object.fromEntries((q.ready || []).map((x) => [String(x.id), x]));
      const conf = box.querySelector(".send-confirm");
      mount(conf, html`<p class="needs-text"><strong>Send ${picked.length} email${picked.length === 1 ? "" : "s"}?</strong></p>
        <ul class="small">${picked.map((n) => { const x = byId[n.dataset.send];
          return html`<li>${x.subject}: ${[...(x.to_addrs || []), ...(x.cc_addrs || [])].join(", ")}</li>`; })}</ul>
        <div class="needs-actions"><button class="btn primary" type="button" data-send-yes>Yes, send</button>
          <button class="btn ghost" type="button" data-send-no>Cancel</button></div>`);
      conf.hidden = false;
      conf.querySelector("[data-send-no]").addEventListener("click", () => { conf.hidden = true; mount(conf, ""); });
      conf.querySelector("[data-send-yes]").addEventListener("click", async (ev) => {
        ev.target.disabled = true;
        try {
          const out = await post("/drafts/send-queue/approve", {
            items: picked.map((n) => ({ id: Number(n.dataset.send), hash: n.dataset.hash })) });
          const why = out.items.filter((i) => !i.ok).map((i) => i.reason);
          toast(`${out.approved} approved.${why.length ? ` ${why.length} not: ${why[0]}` : ""}`, { error: out.approved === 0 });
        } catch (err) { toast(err.message, { error: true }); }
        await onDone();
      });
    }
  });
}
