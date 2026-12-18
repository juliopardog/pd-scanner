// Award intelligence (USAspending.gov) pieces: likely incumbent with confidence,
// top recipients with SDVOSB/VOSB/small flags, subcontracting / teaming, and the
// recompete badge. Used by the lead page (detail.js) and the Recompetes view.
import { html } from "../ui.js";

export const FSRS_TEXT = "Subaward data is self-reported by prime contractors (FSRS) and is often incomplete — no subaward listed does not mean the prime doesn't subcontract.";
const CONF_CLASS = { HIGH: "okb", MEDIUM: "warnb", LOW: "muted" };
const CONF_HELP = {
  HIGH: "Solicitation number, a cited contract number, or this office + NAICS + title tie directly to the award.",
  MEDIUM: "Same agency + NAICS + PSC + title keywords.",
  LOW: "Weak match: a title keyword plus one of office / agency / NAICS / PSC.",
};

export function usd(v) {
  if (v == null || isNaN(v)) return "—";
  const a = Math.abs(v);
  if (a >= 1e9) return `$${(v / 1e9).toFixed(1)}B`;
  if (a >= 1e6) return `$${(v / 1e6).toFixed(a >= 1e7 ? 0 : 1)}M`;
  if (a >= 1e3) return `$${Math.round(v / 1e3)}K`;
  return `$${Math.round(v)}`;
}

const ext = (url, text) => (url ? html`<a href="${url}" target="_blank" rel="noopener noreferrer">${text}</a>` : text);
const dash = (v) => (v == null || v === "" ? "—" : v);

export function confBadge(c) {
  return html`<span class="badge ${CONF_CLASS[c] || "muted"}" title="${CONF_HELP[c] || ""}">${c} confidence</span>`;
}

export function recompeteBadge(on, title = "") {
  return on ? html`<span class="badge warnb" title="${title || "Potential end date inside the recompete window, under one of Pardo's NAICS"}">Recompete watch</span>` : "";
}

/** One flag: true / false / null (unknown — never guessed). */
export function flag(v, basis) {
  if (v === true) return html`<span class="flag yes" title="${basis || ""}">yes</span>`;
  if (v === false) return html`<span class="flag no" title="${basis || ""}">no</span>`;
  return html`<span class="flag unk" title="${basis || "USAspending data does not say"}">unknown</span>`;
}

function candidate(c) {
  const d = c.detail || {};
  const rc = c.recompete || {};
  return html`<li class="intel-cand">
    <div class="row" style="gap:6px;flex-wrap:wrap">${confBadge(c.confidence)}${recompeteBadge(rc.flag, rc.why)}
      <strong>${ext(c.recipient_url, d.recipient_name || c.recipient || "Unknown")}</strong>
      <span class="small muted">UEI ${dash(c.recipient_uei)}</span></div>
    <dl class="intel-kv small">
      <div><dt>Obligated</dt><dd>${usd(d.obligated ?? c.amount)}</dd></div>
      <div><dt>Base + all options</dt><dd>${usd(d.potential_total_value)}</dd></div>
      <div><dt>Start</dt><dd>${dash(d.start_date || c.start)}</dd></div>
      <div><dt>Current end</dt><dd>${dash(d.end_date || c.end)}</dd></div>
      <div><dt>Potential end</dt><dd>${dash(d.potential_end_date)}</dd></div>
      <div><dt>Competition</dt><dd>${dash(d.extent_competed)}</dd></div>
      <div><dt>Set-aside</dt><dd>${dash(d.set_aside)}</dd></div>
      <div><dt>Offers</dt><dd>${dash(d.number_of_offers)}</dd></div>
    </dl>
    <div class="small">${ext(c.url, c.award_id || "award")} <span class="muted">on USAspending.gov</span></div>
    <div class="small muted" style="margin-top:4px">Why: ${c.reason}</div>
    ${c.detail_error ? html`<div class="small warn">Award details unavailable (${c.detail_error}).</div>` : ""}
  </li>`;
}

export function incumbentBlock(inc) {
  if (!inc) return "";
  let body;
  if (inc.status === "found") body = html`<ul class="intel-list">${inc.candidates.map(candidate)}</ul>`;
  else if (inc.status === "none") body = html`<p class="muted" style="margin:0">No incumbent found. None of the awards USAspending returned for this notice ties to it — that is not a guess that there's no incumbent.</p>`;
  else body = html`<p class="warn" style="margin:0">Couldn't match incumbents (${inc.error || inc.status}).</p>`;
  return html`<div class="srow"><div class="label">Likely incumbent</div><div>${body}</div></div>`;
}

export function recipientsBlock(tr) {
  if (!tr) return "";
  const scope = html`NAICS ${tr.naics} at ${tr.agency || "all agencies"}, ${tr.fiscal_years}${tr.agency_note ? html` <span class="warn">(${tr.agency_note})</span>` : ""}`;
  let body;
  if (tr.items && tr.items.length) {
    body = html`<p class="small muted" style="margin:0 0 6px">${scope}</p>
      <div class="oc-wrap" style="margin-top:0"><table class="oc-table intel-table"><thead><tr><th>Recipient</th><th>Obligated</th><th>SDVOSB</th><th>VOSB</th><th>Small</th></tr></thead><tbody>
      ${tr.items.map((r) => html`<tr class="oc-row"><td>${ext(r.url, r.name || "Unknown")}<div class="small muted">UEI ${dash(r.uei)}</div></td>
        <td class="tabular">${usd(r.amount)}</td><td>${flag(r.sdvosb, r.flag_basis && r.flag_basis.sdvosb)}</td>
        <td>${flag(r.vosb, r.flag_basis && r.flag_basis.vosb)}</td><td>${flag(r.small, r.flag_basis && r.flag_basis.small)}</td></tr>`)}
      </tbody></table></div>
      <p class="small muted" style="margin:6px 0 0">Flags come only from USAspending's recipient-type filters for this scope; "unknown" means the data doesn't say.</p>`;
  } else if (tr.status === "none found") body = html`<span class="muted">No contract awards found for ${scope}.</span>`;
  else body = html`<span class="warn">Couldn't load (${tr.error || tr.status}).</span>`;
  return html`<div class="srow"><div class="label">Top recipients</div><div>${body}</div></div>`;
}

function subList(subs) {
  return html`<ul class="intel-subs small">${subs.map((s) => html`<li><strong>${s.name || "Unknown"}</strong>
    <span class="muted"> · UEI ${dash(s.uei)} · ${usd(s.amount)} · ${dash(s.action_date)}</span></li>`)}</ul>`;
}

export function subcontractingBlock(sc) {
  if (!sc) return "";
  const inc = (sc.incumbents || []).map((e) => html`<div style="margin-bottom:8px"><div class="small"><strong>${e.prime_name || "Prime"}</strong> ${ext(e.url, e.award_id || "")}
      ${e.confidence ? html`<span class="muted"> · incumbent ${e.confidence}</span>` : ""}</div>
      ${e.status === "found" ? subList(e.items) : html`<div class="small muted">${e.status === "none found" ? "No subawards reported." : `Couldn't load (${e.error || e.status}).`}</div>`}</div>`);
  const scope = sc.scope;
  let primes = "";
  if (scope) {
    primes = scope.status === "found"
      ? html`<div class="label" style="margin:10px 0 4px">Primes that subcontract · NAICS ${scope.naics} at ${scope.agency || "all agencies"}, ${scope.fiscal_years}</div>
        ${scope.primes.map((p) => html`<details><summary class="small"><strong>${p.prime_name || "Prime"}</strong> · ${p.sub_count} sub${p.sub_count === 1 ? "" : "s"} · ${usd(p.sub_total)}</summary>
          <div class="small" style="margin:4px 0">${ext(p.url, p.prime_award_id || "prime award")} <span class="muted">· prime UEI ${dash(p.prime_uei)}</span></div>${subList(p.subs)}</details>`)}`
      : scope.status === "none found" ? html`<p class="small muted" style="margin:8px 0 0">No subawards reported for NAICS ${scope.naics} at ${scope.agency || "all agencies"}, ${scope.fiscal_years}.</p>`
        : html`<p class="small warn" style="margin:8px 0 0">Couldn't load primes for this NAICS + agency (${scope.error || scope.status}).</p>`;
  }
  return html`<div class="srow"><div class="label">Subcontracting / teaming</div><div>
    ${inc.length ? html`<div class="label" style="margin:0 0 4px">Incumbent's subs</div>${inc}` : ""}
    ${primes}
    ${!inc.length && !scope ? html`<span class="muted">None found.</span>` : ""}
    <p class="small muted" style="margin:8px 0 0">${FSRS_TEXT}</p></div></div>`;
}

/** The award-intel part of the "Who won this before" card. */
export function intelSection(intel) {
  if (!intel) return "";
  if (intel.status === "not applicable") return html`<p class="muted" style="margin:0">Not applicable: ${intel.reason}</p>`;
  if (!("incumbent" in intel)) {
    return intel.status === "error" ? html`<p class="small warn" style="margin:0 0 8px">Award intel failed (${intel.error}).</p>` : "";
  }
  return html`${intel.status === "partial" ? html`<p class="small warn" style="margin:0 0 8px">Partly loaded (a USAspending lookup failed or hit this scan's request cap); the rest fills in on a later scan.</p>` : ""}
    ${incumbentBlock(intel.incumbent)}${recipientsBlock(intel.top_recipients)}${subcontractingBlock(intel.subcontracting)}`;
}

// ---------------------------------------------------------------- pricing comps
// Built by the API from the stored USAspending lookup (awards.comps): real past
// awards, most specific first. A missing field shows "—"; nothing is guessed.
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const BASIS_SHORT = {
  predecessor: "cited contract", likely_current: "possibly current", office: "same office",
  office_psc: "same office, PSC", similar: "same NAICS", agency_psc: "same agency, PSC",
};

/** "2025-03-14" -> "Mar 2025" (read as a plain date, no time-zone shift). */
export function monthYear(d) {
  const m = /^(\d{4})-(\d{2})/.exec(d || "");
  return m ? `${MONTHS[Number(m[2]) - 1] || ""} ${m[1]}`.trim() : "";
}

function compText(c) {
  return [c.recipient || "Unknown", usd(c.amount), monthYear(c.date), c.set_aside].filter(Boolean).join(" · ");
}

function compTitle(cp) {
  const lines = (cp.items || []).map((c) => `${compText(c)} (${c.basis_label || c.basis}${c.date_kind === "start" ? "; date is the start date" : ""})`);
  if (cp.median_amount != null) lines.push(`Median of ${cp.count} found: ${usd(cp.median_amount)}`);
  lines.push("Past federal awards from USAspending.gov");
  return lines.join("\n");
}

/** One muted line for a notice card or list row: "Comps: ACME LLC · $412K · Mar 2025 · SDVOSB  +2 more".
 *  No links inside (the whole row is already a link). `cls` fits the host: "s" in list rows. */
export function compsLine(cp, cls = "small muted") {
  if (!cp || cp.status === "not applicable") return "";
  const box = (body, title = "") => html`<div class="${cls} comps" title="${title}">${body}</div>`;
  if (cp.status === "pending") return box("Comps pending", "Past awards are looked up on the next scans.");
  if (cp.status === "error") return box("Comps unavailable", cp.error || "");
  if (!cp.items || !cp.items.length) return box("No comps found", "USAspending had no similar past awards for this notice.");
  const c = cp.items[0];
  const more = cp.count - 1;
  return box(html`<span class="label">Comps</span> <strong>${c.recipient || "Unknown"}</strong> ${usd(c.amount)}${c.date ? ` · ${monthYear(c.date)}` : ""}${c.set_aside ? ` · ${c.set_aside}` : ""}${more > 0 ? html` <span class="muted">+${more} more</span>` : ""}`,
    compTitle(cp));
}

/** "Recent comps" table at the top of the lead page's "Who won this before" card. */
export function compsTable(cp) {
  if (!cp || cp.status === "not applicable" || cp.status === "pending") return "";
  const head = html`<div class="label" style="margin:0 0 4px">Recent comps${cp.median_amount != null ? html` <span class="muted">· median ${usd(cp.median_amount)} of ${cp.count}</span>` : ""}</div>`;
  if (cp.status === "error") return html`<div class="comps-block">${head}<p class="small muted" style="margin:0 0 12px">Comps unavailable${cp.error ? ` (${cp.error})` : ""}.</p></div>`;
  if (!cp.items || !cp.items.length) return html`<div class="comps-block">${head}<p class="small muted" style="margin:0 0 12px">No comps found.</p></div>`;
  return html`<div class="comps-block">${head}
    <div class="oc-wrap" style="margin-top:0"><table class="oc-table intel-table comps-table"><thead><tr><th>Winner</th><th>Amount</th><th>Date</th><th>Set-aside</th><th>Why it's a comp</th><th>Award</th></tr></thead><tbody>
    ${cp.items.map((c) => html`<tr class="oc-row"><td>${c.recipient || "Unknown"}</td><td class="tabular">${usd(c.amount)}</td>
      <td class="tabular" title="${c.date_kind === "start" ? "Start date (signed date not in this older lookup)" : "Date the award was signed"}">${c.date || "—"}</td>
      <td title="${c.set_aside_text || "USAspending detail not loaded for this award"}">${c.set_aside || "—"}</td>
      <td class="small" title="${c.basis_label || ""}">${BASIS_SHORT[c.basis] || c.basis}</td>
      <td>${ext(c.url, c.award_id || "award")}</td></tr>`)}
    </tbody></table></div>
    ${cp.more > 0 ? html`<p class="small muted" style="margin:4px 0 0">${cp.more} more below.</p>` : ""}</div>`;
}
