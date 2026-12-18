// Georgia Procurement Registry: pre-bid conferences in the window + open events that fit.
import { get, post } from "../api.js";
import { empty, errorBox, fmtWhen, html, icon, mount, num, skeleton, toast } from "../ui.js";

function eventItem(e) {
  const c = e.conference || {};
  const conf = c.attendance
    ? html`<span class="badge ${c.mandatory ? "fail" : ""}">${c.mandatory ? "Mandatory" : "Optional"} pre-bid ${c.raw || ""}${e.when ? ` · ${e.when}` : ""}</span>`
    : "";
  return html`<article class="list-item" style="display:block">
    <div class="row" style="gap:8px;flex-wrap:wrap">
      ${e.fit ? html`<span class="badge okb">fit</span>` : ""}${conf}
      ${e.close_discrepancy ? html`<span class="badge fail" title="${e.close_discrepancy}">close time differs</span>` : ""}
    </div>
    <a class="t" href="${e.url}" target="_blank" rel="noopener">${e.title} ${icon("ext")}</a>
    <span class="s" style="display:block">${e.agency_name || "?"} · ${e.government_type || "?"} · ${e.category_type || "category ?"} · due ${e.closing_str || "?"}</span>
    ${c.address || c.location ? html`<span class="s" style="display:block">Where: ${[c.location, c.address].filter(Boolean).join(", ")}</span>` : ""}
    ${c.comments ? html`<span class="s" style="display:block;white-space:pre-line">Comments: ${c.comments}</span>` : ""}
    ${e.close_discrepancy ? html`<span class="s danger" style="display:block">${e.close_discrepancy}</span>` : ""}
    ${e.external_url ? html`<span class="s" style="display:block">Bid portal (${e.portal || "agency site"}, view only): <a href="${e.external_url}" target="_blank" rel="noopener">${e.external_url}</a></span>` : ""}
    <div style="margin-top:8px"><button type="button" class="btn sm primary" data-pipeline="${e.esource_number}">Add to pipeline</button></div>
  </article>`;
}

export async function render(el, { isCurrent }) {
  mount(el, html`<div class="page-head"><div><div class="label primary">GPR</div><h1>Georgia Procurement Registry</h1></div>
    <p class="small muted" style="margin:0;max-width:460px">State, city, county and school-district bids. Checked weekdays ~7:40 AM ET. Pre-bid window: today and the next 3 business days.</p></div>
    <div id="gpr">${skeleton(3)}</div>`);
  const box = el.querySelector("#gpr");
  let status, pre, fit;
  try {
    [status, pre, fit] = await Promise.all([get("/gpr/status"), get("/gpr/prebids"), get("/gpr/events", { fit: "true", limit: 300 })]);
  } catch (err) { if (isCurrent()) mount(box, errorBox(err)); return; }
  if (!isCurrent()) return;
  const last = status.last_run;
  mount(box, html`
    <p class="small muted">${status.enabled ? "On" : "Off (gpr.enabled in the profile)"} ·
      last check ${last ? html`${fmtWhen(last.started_at)} (${last.status})` : "never"} ·
      ${num(status.open_events)} open events, ${num(status.open_fit)} fit
      ${status.problem ? html` · <strong class="danger">${status.problem}</strong>` : ""}</p>
    <section class="section"><h3>Pre-bid conferences in the window (${num(pre.total)})</h3>
      ${pre.items.length ? pre.items.map(eventItem) : empty("No conference in the window.", "Mandatory pre-bids show here and in the morning email.")}</section>
    <section class="section"><h3>Open events that fit (${num(fit.total)})</h3>
      ${fit.items.length ? fit.items.map(eventItem) : empty("No open GPR event fits right now.", "Tune gpr.fit in the profile YAML.")}</section>`);
  box.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-pipeline]");
    if (!b) return;
    const id = b.dataset.pipeline;
    b.disabled = true;
    try {
      const added = await post(`/gpr/events/${encodeURIComponent(id)}/promote`);
      const noticeId = (added && added.notice_id) || id;
      await post(`/opportunities/${encodeURIComponent(noticeId)}/feedback`, { label: "bid" });
      b.textContent = "On pipeline";
      toast("Added to the bid pipeline.");
    } catch (err) {
      toast(err.message, { error: true });
      b.disabled = false;
    }
  });
}
