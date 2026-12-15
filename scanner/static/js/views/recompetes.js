// Recompete watch: federal awards under Pardo's NAICS whose potential end date
// (base + all options) is inside the window (profile award_intel.recompete_watch,
// default 6-18 months out). Read-only; data cached from USAspending.gov.
import { get } from "../api.js";
import { empty, errorBox, html, mount, skeleton } from "../ui.js";
import { confBadge, flag, usd } from "./awardintel.js";

function row(a) {
  const notices = a.notices || [];
  return html`<tr class="oc-row">
    <td><a href="${a.url}" target="_blank" rel="noopener noreferrer">${a.award_id || "award"}</a>
      <div class="small muted">${a.awarding_sub_agency || a.awarding_agency || ""}${a.awarding_office ? ` · ${a.awarding_office}` : ""}</div>
      ${a.description ? html`<div class="small muted award-desc">${a.description}</div>` : ""}</td>
    <td><strong>${a.recipient_name || "Unknown"}</strong><div class="small muted">UEI ${a.recipient_uei || "—"}</div>
      <div class="small">SDVOSB ${flag(a.flags && a.flags.sdvosb)} · small ${flag(a.flags && a.flags.small)}</div></td>
    <td class="tabular"><strong>${a.potential_end_date}</strong><div class="small muted">${a.months_out} months out · current end ${a.end_date || "—"}</div></td>
    <td class="tabular">${usd(a.potential_total_value)}<div class="small muted">obligated ${usd(a.obligated)}</div></td>
    <td class="small">NAICS ${a.naics || "—"}${a.psc ? ` · PSC ${a.psc}` : ""}<div class="muted">${a.set_aside || "set-aside —"} · ${a.extent_competed || "competition —"}${a.number_of_offers != null ? ` · ${a.number_of_offers} offers` : ""}</div></td>
    <td class="small">${notices.length ? notices.map((n) => html`<div><a href="#/opp/${encodeURIComponent(n.notice_id)}">${n.title || n.notice_id}</a> ${confBadge(n.confidence)}</div>`) : html`<span class="muted">—</span>`}</td>
  </tr>`;
}

export async function render(el, { isCurrent }) {
  mount(el, html`<div class="page-head"><div><div class="label primary">Award intel</div><h1>Recompete watch</h1></div>
    <p class="small muted" style="margin:0;max-width:480px">Federal contracts under Pardo's NAICS codes whose potential end date falls inside the recompete window. From USAspending.gov, refreshed by the scans. Contracts with no potential end date are never flagged.</p></div>
    <div id="rw">${skeleton(2)}</div>`);
  const box = el.querySelector("#rw");
  let d;
  try { d = await get("/recompete-watch"); } catch (err) { if (isCurrent()) mount(box, errorBox(err)); return; }
  if (!isCurrent()) return;
  const w = d.window;
  mount(box, html`<p class="small muted">Window: potential end ${w.start} to ${w.end} (${w.min_months}–${w.max_months} months out) · NAICS ${d.naics.join(", ")} · ${d.total} contract${d.total === 1 ? "" : "s"}${d.unknown_potential_end ? ` · ${d.unknown_potential_end} more with no potential end date (not flagged)` : ""}</p>
    ${d.items.length ? html`<section class="card awards-card"><div class="oc-wrap"><table class="oc-table"><thead><tr><th>Award</th><th>Incumbent</th><th>Potential end</th><th>Base + all options</th><th>Codes</th><th>Linked notices</th></tr></thead>
      <tbody>${d.items.map(row)}</tbody></table></div></section>`
      : empty("Nothing in the window yet.", "Each scan sweeps Pardo's NAICS and checks likely incumbents; awards land here when their potential end date is in the window.")}`);
}
