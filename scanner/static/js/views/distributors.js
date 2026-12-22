// Distributor credit lines and quote requests. Net-30 headroom is live:
// committed and ordered quotes use the line; requested and quoted are pending;
// paid, expired, declined and canceled free it. Nothing here changes a bid.
import { get, patch, post } from "../api.js";
import { empty, errorBox, fmtWhen, html, mount, skeleton, toast } from "../ui.js";

const LINE_STATUSES = ["active", "pending", "inactive"];
const LINE_LABEL = { active: "Active", pending: "Pending", inactive: "Inactive" };
const QUOTE_STATUSES = ["requested", "quoted", "committed", "ordered", "paid", "expired", "declined", "canceled"];
const QUOTE_LABEL = {
  requested: "Requested", quoted: "Quoted", committed: "Committed", ordered: "Ordered",
  paid: "Paid", expired: "Expired", declined: "Declined", canceled: "Canceled",
};

const filters = { distributor: "", status: "", q: "" };

function usd(v) {
  if (v == null || v === "") return "—";
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  const cents = Math.round(Math.abs(n) * 100) % 100 !== 0;
  return n.toLocaleString("en-US", {
    style: "currency", currency: "USD", minimumFractionDigits: cents ? 2 : 0, maximumFractionDigits: 2,
  });
}

function headroomWord(row) {
  if (!row) return "";
  if (row.over_limit) return "Over the credit line";
  if (row.tight_headroom) return "Tight headroom";
  return "Room left";
}

function headroomClass(row) {
  if (!row) return "";
  if (row.over_limit) return "bad";
  if (row.tight_headroom) return "warn";
  return "";
}

function utilBar(d) {
  const limit = Number(d.credit_limit) || 0;
  const committed = Math.max(0, Number(d.committed_amount) || 0);
  const pending = Math.max(0, Number(d.pending_amount) || 0);
  if (limit <= 0) {
    const hot = committed > 0 || pending > 0;
    return html`<div class="util-bar" title="No credit limit set">${hot ? html`<span class="over" style="width:100%"></span>` : ""}</div>`;
  }
  const used = Math.min(100, (committed / limit) * 100);
  const pipe = Math.min(Math.max(0, 100 - used), (pending / limit) * 100);
  const cls = committed > limit ? "over" : "committed";
  const pct = d.utilization_pct == null ? "no limit" : `${d.utilization_pct}% of the line is committed`;
  return html`<div class="util-bar" title="${pct}"><span class="${cls}" style="width:${used}%"></span><span class="pending" style="width:${pipe}%"></span></div>`;
}

function kpi(label, value, sub, tone) {
  return html`<div class="kpi ${tone || ""}"><div class="label">${label}</div><div class="value ${Number(value) === 0 ? "zero" : ""}">${usd(value)}</div><div class="sub">${sub}</div></div>`;
}

function lineCard(d) {
  const tone = d.over_limit ? "over" : d.tight_headroom ? "tight" : "";
  const remainTone = headroomClass(d);
  return html`<article class="card dist-card ${tone}">
    <div class="section-head" style="margin-bottom:6px">
      <h3 style="font-size:22px;margin:0">${d.name}</h3>
      <span class="badge ds-${d.status}">${LINE_LABEL[d.status] || d.status}</span>
    </div>
    <div class="small muted">${d.terms || "Net-30"}${d.account_ref ? html` · acct ${d.account_ref}` : ""}${d.rep_name ? html` · ${d.rep_name}` : ""}</div>
    ${utilBar(d)}
    <div class="legend"><span><i class="seg-naics"></i>Committed</span><span><i class="seg-pending"></i>Pending</span>
      <span class="tabular">${d.utilization_pct == null ? "No limit set" : `${d.utilization_pct}% used`}</span></div>
    <div class="dist-metrics">
      <div><div class="lbl">Credit limit</div><div class="val tabular">${usd(d.credit_limit)}</div></div>
      <div><div class="lbl">Committed</div><div class="val tabular">${usd(d.committed_amount)}</div></div>
      <div><div class="lbl">Pending quotes</div><div class="val tabular">${usd(d.pending_amount)}</div></div>
      <div><div class="lbl">${headroomWord(d)}</div><div class="val tabular ${remainTone}">${usd(d.remaining_headroom)}</div></div>
    </div>
    <p class="small muted" style="margin:0 0 8px">After pending quotes: ${usd(d.projected_headroom)}. ${d.quote_counts.total} quote${d.quote_counts.total === 1 ? "" : "s"}.</p>
    ${d.notes ? html`<p class="small" style="margin:0 0 8px">${d.notes}</p>` : ""}
    <form class="dist-edit" data-dist="${d.id}">
      <label class="label">Credit limit
        <input class="input" name="credit_limit" type="number" min="0" step="0.01" value="${d.credit_limit}"></label>
      <label class="label">Status
        <select class="input" name="status">${LINE_STATUSES.map((s) => html`<option value="${s}" ${s === d.status ? "selected" : ""}>${LINE_LABEL[s]}</option>`)}</select></label>
      <label class="label">Notes
        <input class="input" name="notes" maxlength="4000" value="${d.notes || ""}"></label>
      <label class="label wide" title="Brands you can buy through this account, one per line or comma separated. Only an Active account counts: its brands stop being gaps on leads and get the sourcing bonus.">Brands carried
        <textarea class="input" name="brands" rows="2" placeholder="Zebra, Bogen, APC">${(d.brands || []).join(", ")}</textarea></label>
      <button class="btn sm" type="submit">Save line</button>
    </form>
  </article>`;
}

function quoteRows(items) {
  return items.map((q) => html`<tr class="oc-row">
    <td data-th="Notice">${q.notice_id ? html`<a href="#/opp/${encodeURIComponent(q.notice_id)}">${q.notice_title || q.notice_id}</a>` : "—"}
      <div class="small muted">${q.solicitation_number || ""}</div>
      ${q.notes ? html`<div class="small muted">${q.notes}</div>` : ""}</td>
    <td data-th="Distributor">${q.distributor_name || "—"}</td>
    <td data-th="Status"><select class="input" data-qstatus="${q.id}" aria-label="Quote status">
      ${QUOTE_STATUSES.map((s) => html`<option value="${s}" ${s === q.status ? "selected" : ""}>${QUOTE_LABEL[s]}</option>`)}</select></td>
    <td data-th="Amount"><input class="input tabular" data-qamount="${q.id}" type="number" min="0" step="0.01" value="${q.quote_amount ?? ""}" aria-label="Quote amount"></td>
    <td data-th="Ref">${q.quote_ref || "—"}</td>
    <td class="small" data-th="Requested">${q.requested_at ? fmtWhen(q.requested_at) : "—"}${q.expires_at ? html`<div class="muted">expires ${fmtWhen(q.expires_at)}</div>` : ""}</td>
  </tr>`);
}

export async function render(el, { isCurrent }) {
  mount(el, html`<div class="page-head"><div>
      <div class="label primary">Net-30</div><h1>Distributors</h1>
    </div>
    <p class="small muted" style="margin:0;max-width:460px">Credit lines and the quote requests sent on each notice. Committed and ordered quotes use the line. Requested and quoted quotes are pending. Paid, expired, declined and canceled quotes free it. A bid's status does not change from here.</p>
  </div><div id="dist-body">${skeleton(3)}</div>`);
  const body = el.querySelector("#dist-body");

  async function load() {
    let lines, quotes;
    try {
      [lines, quotes] = await Promise.all([
        get("/api/distributors"),
        get("/api/distributor-quotes"),
      ]);
    } catch (err) {
      if (isCurrent()) mount(body, errorBox(err));
      return;
    }
    if (!isCurrent()) return;
    let notices = [];
    try {
      const found = await get("/opportunities", {
        limit: 40, sort: "deadline", open_only: true,
        bucket: ["interested", "maybe"], also_labels: ["bid", "interested", "research"],
        ...(filters.q ? { q: filters.q } : {}),
      });
      notices = found.items || [];
    } catch { /* the paste-an-id field still logs a quote */ }
    if (!isCurrent()) return;
    paint(lines, quotes, notices);
  }

  function paint(lines, quotes, notices) {
    const t = lines.totals || {};
    const tone = headroomClass(t);
    const dists = lines.distributors || [];
    const allQuotes = quotes.quotes || [];
    const shown = allQuotes.filter((q) => (
      (!filters.distributor || String(q.distributor_id) === filters.distributor)
      && (!filters.status || q.status === filters.status)
    ));
    mount(body, html`
      <div class="kpis dist-kpis">
        ${kpi("Total credit limit", t.credit_limit, `${t.active_count || 0} active of ${t.line_count || 0} lines`, "")}
        ${kpi("Committed exposure", t.committed_amount, "Committed and ordered quotes", "")}
        ${kpi("Pending quotes", t.pending_amount, "Requested and quoted", "")}
        ${kpi("Remaining Net-30 headroom", t.remaining_headroom, headroomWord(t), tone === "bad" ? "bad" : tone === "warn" ? "warn" : "hot")}
      </div>

      <div class="section-head" style="margin-top:28px"><h2>Credit lines</h2></div>
      <div class="dist-grid">${dists.map(lineCard)}</div>
      <details class="card" style="margin-top:12px">
        <summary class="small">Add a distributor line</summary>
        <form class="oc-form" id="dist-add" style="margin-top:10px">
          <label class="label">Name<input class="input" name="name" required maxlength="255" placeholder="Ingram Micro"></label>
          <label class="label">Credit limit<input class="input" name="credit_limit" type="number" min="0" step="0.01" value="0"></label>
          <label class="label">Terms<input class="input" name="terms" maxlength="32" value="Net-30"></label>
          <label class="label">Status<select class="input" name="status">${LINE_STATUSES.map((s) => html`<option value="${s}" ${s === "pending" ? "selected" : ""}>${LINE_LABEL[s]}</option>`)}</select></label>
          <label class="label wide">Notes<input class="input" name="notes" maxlength="4000"></label>
          <div class="oc-actions"><button class="btn" type="submit">Add line</button></div>
        </form>
      </details>

      <div class="section-head" style="margin-top:28px"><h2>Quote requests</h2><span class="label">${shown.length} shown</span></div>
      <form class="oc-form" id="dist-filters">
        <label class="label">Distributor
          <select class="input" name="distributor">
            <option value="" ${filters.distributor === "" ? "selected" : ""}>All lines</option>
            ${dists.map((d) => html`<option value="${d.id}" ${filters.distributor === String(d.id) ? "selected" : ""}>${d.name}</option>`)}
          </select></label>
        <label class="label">Status
          <select class="input" name="status">
            <option value="" ${filters.status === "" ? "selected" : ""}>All statuses</option>
            ${QUOTE_STATUSES.map((s) => html`<option value="${s}" ${filters.status === s ? "selected" : ""}>${QUOTE_LABEL[s]}</option>`)}
          </select></label>
      </form>
      ${shown.length ? html`<section class="card flush" style="margin-top:12px"><div class="oc-wrap"><table class="oc-table"><thead><tr>
          <th>Notice</th><th>Distributor</th><th>Status</th><th>Amount</th><th>Ref</th><th>Requested</th>
        </tr></thead><tbody>${quoteRows(shown)}</tbody></table></div></section>`
        : empty("No quote requests in this view.", "Log one below. Cancel or decline a quote to free the line; the row stays.")}

      <div class="section-head" style="margin-top:28px"><h2>Log a quote request</h2></div>
      <form class="oc-form" id="dist-find">
        <label class="label wide">Find a notice
          <input class="input" name="find" value="${filters.q}" placeholder="Title, solicitation, or notice id"></label>
        <div class="oc-actions"><button class="btn" type="submit">Find</button></div>
      </form>
      <form class="card oc-form" id="dist-log">
        <label class="label wide">Notice
          <select class="input" name="notice_id">
            <option value="">Select a notice</option>
            ${notices.map((n) => html`<option value="${n.notice_id}">${n.solicitation_number || n.notice_id} — ${n.title || "Untitled"}</option>`)}
          </select></label>
        <label class="label">Or paste a notice id
          <input class="input" name="notice_paste" maxlength="64" placeholder="Used when it is not in the list"></label>
        <label class="label">Distributor
          <select class="input" name="distributor_id" id="log-dist" required>
            ${dists.map((d) => html`<option value="${d.id}">${d.name}</option>`)}
          </select></label>
        <label class="label">Amount
          <input class="input" name="quote_amount" type="number" min="0" step="0.01" placeholder="Leave blank if they have not priced it"></label>
        <label class="label">Status
          <select class="input" name="status">${QUOTE_STATUSES.map((s) => html`<option value="${s}" ${s === "requested" ? "selected" : ""}>${QUOTE_LABEL[s]}</option>`)}</select></label>
        <label class="label">Reference
          <input class="input" name="quote_ref" maxlength="128"></label>
        <label class="label">Expires
          <input class="input" name="expires_at" type="date"></label>
        <label class="label wide">Notes
          <input class="input" name="notes" maxlength="4000"></label>
        <div class="wide" id="log-head"></div>
        <div class="oc-actions"><button class="btn primary" type="submit">Log quote request</button></div>
      </form>`);

    const byId = Object.fromEntries(dists.map((d) => [String(d.id), d]));
    const logHead = body.querySelector("#log-head");
    const showHead = () => {
      const id = body.querySelector("#log-dist")?.value;
      if (logHead) mount(logHead, html`<p class="small muted" style="margin:0">${headroomWord(byId[id])}: ${usd(byId[id]?.remaining_headroom)} remaining, ${usd(byId[id]?.projected_headroom)} after pending quotes.</p>`);
    };
    showHead();
    body.querySelector("#log-dist")?.addEventListener("change", showHead);

    body.querySelectorAll("form[data-dist]").forEach((form) => {
      form.addEventListener("submit", async (ev) => {
        ev.preventDefault();
        const f = new FormData(form);
        const btn = form.querySelector("button");
        btn.disabled = true;
        try {
          const notes = String(f.get("notes") || "").trim();
          await patch(`/api/distributors/${form.dataset.dist}`, {
            credit_limit: Number(f.get("credit_limit")),
            status: f.get("status"),
            notes: notes || null,
            brands: String(f.get("brands") || "").trim() || null,
          });
          toast("Credit line saved. Headroom updated.");
          load();
        } catch (err) {
          toast(err.message, { error: true });
          btn.disabled = false;
        }
      });
    });

    body.querySelector("#dist-add")?.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const form = ev.currentTarget;
      const f = new FormData(form);
      const btn = form.querySelector("button");
      btn.disabled = true;
      try {
        await post("/api/distributors", {
          name: String(f.get("name") || "").trim(),
          credit_limit: Number(f.get("credit_limit") || 0),
          terms: String(f.get("terms") || "").trim() || "Net-30",
          status: f.get("status"),
          notes: String(f.get("notes") || "").trim() || null,
        });
        toast("Distributor line added.");
        load();
      } catch (err) {
        toast(err.message, { error: true });
        btn.disabled = false;
      }
    });

    const filterForm = body.querySelector("#dist-filters");
    filterForm.addEventListener("change", () => {
      const f = new FormData(filterForm);
      filters.distributor = String(f.get("distributor") || "");
      filters.status = String(f.get("status") || "");
      paint(lines, quotes, notices);
    });

    body.querySelectorAll("[data-qstatus]").forEach((sel) => {
      sel.addEventListener("change", async () => {
        try {
          await patch(`/api/distributor-quotes/${sel.dataset.qstatus}`, { status: sel.value });
          toast("Quote updated. Headroom refreshed.");
          load();
        } catch (err) {
          toast(err.message, { error: true });
          load();
        }
      });
    });
    body.querySelectorAll("[data-qamount]").forEach((input) => {
      input.addEventListener("change", async () => {
        const raw = input.value.trim();
        try {
          await patch(`/api/distributor-quotes/${input.dataset.qamount}`, { quote_amount: raw === "" ? null : Number(raw) });
          toast("Amount saved. Headroom refreshed.");
          load();
        } catch (err) {
          toast(err.message, { error: true });
          load();
        }
      });
    });

    body.querySelector("#dist-find").addEventListener("submit", (ev) => {
      ev.preventDefault();
      filters.q = String(new FormData(ev.currentTarget).get("find") || "").trim();
      load();
    });

    const log = body.querySelector("#dist-log");
    log.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const f = new FormData(log);
      const noticeId = String(f.get("notice_paste") || "").trim() || String(f.get("notice_id") || "").trim();
      if (!noticeId) {
        toast("Select a notice or paste its id.", { error: true });
        return;
      }
      const btn = log.querySelector("button");
      const amount = String(f.get("quote_amount") || "").trim();
      btn.disabled = true;
      try {
        await post("/api/distributor-quotes", {
          notice_id: noticeId,
          distributor_id: Number(f.get("distributor_id")),
          quote_amount: amount === "" ? null : Number(amount),
          status: f.get("status") || "requested",
          quote_ref: String(f.get("quote_ref") || "").trim() || null,
          notes: String(f.get("notes") || "").trim() || null,
          expires_at: f.get("expires_at") || null,
        });
        toast("Quote request logged. Headroom updated.");
        load();
      } catch (err) {
        toast(err.message, { error: true });
        btn.disabled = false;
      }
    });
  }

  load();
}
