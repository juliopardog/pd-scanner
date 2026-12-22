// Buying offices (Dec 22): offices that award small IT hardware buys to
// service-disabled veteran-owned and veteran-owned firms, from USAspending.gov.
// Many small buys never reach SAM.gov, so these are the offices to get to know.
import { get, post } from "../api.js";
import { empty, errorBox, fmtWhen, html, mount, skeleton, toast } from "../ui.js";
import { usd } from "./awardintel.js";

function office(o, i) {
  return html`<article class="card">
    <div class="section-head"><h2>${i + 1}. ${o.agency || "Agency not listed"} <span class="muted">· office ${o.office_code}</span></h2>
      <span class="label">${o.awards} award${o.awards === 1 ? "" : "s"} · ${usd(o.total_amount)} · ${o.vendors} vendor${o.vendors === 1 ? "" : "s"}</span></div>
    <p class="small muted" style="margin:0 0 6px">Latest award ${o.last_award_date || "date not listed"}.</p>
    <ul class="reasons small">${(o.recent || []).map((r) => html`<li>
      <span class="tabular">${r.date || ""}</span> · ${r.recipient || "Unknown"} · ${usd(r.amount)}
      ${r.description ? html` · <span class="muted">${r.description}</span>` : ""}
      ${r.url ? html` · <a href="${r.url}" target="_blank" rel="noopener noreferrer">award</a>` : ""}</li>`)}</ul>
  </article>`;
}

export async function render(el) {
  mount(el, html`<div class="section">${skeleton(3)}</div>`);
  async function load() {
    let d;
    try { d = await get("/buyers", { limit: 50 }); } catch (e) { mount(el, errorBox(e)); return; }
    const s = d.scope || {};
    mount(el, html`<div class="section">
      <p class="small">Offices that awarded IT hardware buys of ${usd(s.min_amount)} to ${usd(s.max_amount)} to ${s.winners || "veteran-owned"} businesses in the last ${s.years || 3} years${d.window_start ? ` (the newest awards only, back to ${d.window_start})` : ""} (USAspending.gov, refreshed weekly${d.refreshed_at ? `, last ${fmtWhen(d.refreshed_at)}` : ""}). Many small buys never reach SAM.gov, so these are the offices worth getting on the RFQ list for.</p>
      <button class="btn ghost sm" id="buyers-refresh" type="button">Refresh now</button>
      ${d.items.length ? d.items.map(office) : empty("No list yet.", "The next scan builds it from USAspending.gov, or press Refresh now.")}
    </div>`);
    el.querySelector("#buyers-refresh")?.addEventListener("click", async (ev) => {
      ev.currentTarget.disabled = true;
      try {
        const r = await post("/buyers/refresh", {});
        toast(r.error ? `USAspending didn't answer (${r.error}). The last list stays.` : `Found ${r.offices} offices from ${r.awards} awards.`, r.error ? { error: true } : {});
        load();
      } catch (e) { toast(e.message, { error: true }); ev.currentTarget.disabled = false; }
    });
  }
  return load();
}
