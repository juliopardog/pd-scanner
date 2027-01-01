import { api, get, patch, post, put } from "../api.js";
import {
  creditFitBadge, linecardBadges, fastWinBadge, nmrBadge, originBadge, trapBadges,
  agency, BASIS, bucketBadge, captureBadge, CHANNEL, due, flagBadges, laneBadge, empty, errorBox, fmtFull, fmtWhen, html, icon, LABELS, sourceBadge,
  labelBadge, fitStaleBadge, mount, noteBody, noteLabel, num, parseReason, raw, REJECT, samCancelledBadge, scoreRing,
  setAsideBadge, skeleton, staleNoteBadge, toast, trackName, TZ,
} from "../ui.js";
import { compsTable, intelSection, recompeteBadge, usd } from "./awardintel.js";
import { actionBlock, bindActionButtons } from "./approvals.js";

const WATCH_STATUS = {
  OK: "no change since the last check", CHANGED: "changed on SAM.gov: re-validate", CANCELLED: "CANCELLED on SAM.gov",
  UNKNOWN: "could not check: state UNKNOWN, not 'no change'",
  GONE: "SAM.gov keeps answering \"not found\": no longer checked",
};

function localInput(iso) {      // ISO (UTC) -> "YYYY-MM-DDTHH:MM" in this browser's time zone
  const d = new Date(iso), p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

const GATE_CLASS = { PASS: "muted", REVIEW: "warn", FAIL: "danger" };
const SV_TEXT = {
  none: "none mentioned", unknown: "UNKNOWN (no text read)", mandatory: "MANDATORY", optional: "optional",
  CONFLICT: "CONFLICT: wording says mandatory AND optional", multiple: "mandatory, several dates",
  SITE_VISIT_MISSED: "MANDATORY, date passed (missed)", mentioned: "mentioned, attendance not stated",
};
const LABOR = { NONE: "not mentioned", REFERENCED: "clause / wage determination referenced", APPLIES: "applies",
  NOT_APPLICABLE: "stated not applicable", AMBIGUOUS: "AMBIGUOUS: says both" };
const gateMoney = (v) => (v >= 1e6 ? `$${(v / 1e6).toFixed(v % 1e6 ? 2 : 0)}M` : `$${Math.round(v).toLocaleString()}`);

/** Solicitation-document gate (Gap 4): PASS / REVIEW / FAIL from the description + attachment text. */
function gateCard(g) {
  const head = (r) => html`<div class="section-head"><h2>Document gate</h2>${r}</div>`;
  if (!g) return html`<section class="card">${head("")}<p class="muted small" style="margin:0">Not evaluated yet. Open notices scoring Interested or Maybe, and ones you label Interested or Bid, are checked every scan.</p></section>`;
  const sv = g.site_visit || {};
  const m = g.magnitude;
  const tr = g.trades;
  const jv = (g.jev && g.jev.notes) || [];
  return html`<section class="card">${head(html`<span class="label">${g.confidence} confidence · ${fmtWhen(g.evaluated_at)}</span>`)}
    <div class="stack small" style="gap:6px">
      <div class="${GATE_CLASS[g.result] || ""}"><strong>${g.result}</strong>${g.reasons.length ? ` · ${g.reasons.join(", ")}` : ""}</div>
      ${g.text_read ? "" : html`<div class="warn">No description or attachment text was read: checks are UNKNOWN, not clear.</div>`}
      <div><span class="label">Site visit / pre-bid</span> ${SV_TEXT[sv.status] || sv.status || "—"}${sv.date ? ` · ${sv.date}${sv.time ? " " + sv.time : ""}` : ""}${!sv.date && (sv.dates || []).length ? ` · ${sv.dates.join(", ")}` : ""}</div>
      ${(sv.hits || []).slice(0, 3).map((h) => html`<div class="muted">“${h.snippet}” <span class="label">${h.kind}${h.borrowed ? " (from next sentence)" : ""}</span></div>`)}
      ${g.questions_deadline ? html`<div><span class="label">Questions due</span> ${g.questions_deadline.slice(0, 10)}</div>` : ""}
      <div><span class="label">Stated magnitude</span> ${m ? `${gateMoney(m.low)}${m.high !== m.low ? " to " + gateMoney(m.high) : ""}${m.flag ? " · " + m.flag : ""}` : "—"}</div>
      <div><span class="label">Davis-Bacon</span> ${LABOR[g.davis_bacon] || "—"} · <span class="label">Service Contract Act</span> ${LABOR[g.sca] || "—"}</div>
      ${Object.keys(g.flags || {}).length ? html`<div><span class="label">Flags</span> ${Object.keys(g.flags).join(", ")}</div>` : ""}
      ${tr ? html`<div><span class="label">Core trades</span> ${num(tr.count)}${tr.counted.length ? ` (${tr.counted.join(", ")})` : ""}${tr.sf ? ` · ${num(tr.sf)} SF` : ""}</div>` : ""}
      ${jv.map((n) => html`<div><span class="label">Jev</span> ${n}</div>`)}
      ${(g.notes || []).length ? html`<ul class="reasons">${g.notes.map((n) => html`<li>${n}</li>`)}</ul>` : ""}
    </div></section>`;
}

const VALUE_CLASS = { HIGH: "", MEDIUM: "", LOW: "warn", UNKNOWN: "muted" };
const RUNG = { stated: "stated magnitude", predecessor: "linked predecessor award", office_psc: "this office, same PSC",
  agency_psc: "agency-wide proxy, not this office", unknown: "unknown" };

/** TD SYNNEX line card vendor matches, non-line-card gaps (e.g. Zebra, Bogen), and $25K credit fit. */
function linecardCard(lc, noticeId) {
  const head = (r) => html`<div class="section-head"><h2>TD SYNNEX line card &amp; credit fit</h2>${r}</div>`;
  if (!lc) return html`<section class="card">${head("")}<p class="muted small" style="margin:0">Not checked yet.</p></section>`;
  const vendors = lc.vendors || [];
  const gaps = lc.gaps || [];
  const fit = lc.credit_fit || {};
  return html`<section class="card lc-card">${head(html`<button class="btn ghost small" data-linecard="${noticeId}">Re-check</button>`)}
    <div class="stack small" style="gap:10px">
      ${sourcingLine(lc.sourcing)}
      <div class="row" style="align-items:center;gap:8px;flex-wrap:wrap">
        ${creditFitBadge(fit, { showUnknown: true })}
        <span>${fit.summary || "Credit fit unknown."}</span>
      </div>
      ${fit.basis ? html`<div class="muted"><span class="label">Value basis</span> ${fit.basis}${fit.confidence && fit.confidence !== "UNKNOWN" ? ` (${fit.confidence})` : ""}</div>` : ""}
      ${vendors.length ? html`<div><div class="label" style="margin-bottom:6px">Matched on TD SYNNEX March 2026 line card</div>
        <ul class="reasons">${vendors.map((v) => html`<li>
          <span class="badge ${v.tier === "shared" ? "lc-shared" : "okb"}">${v.tier === "direct" ? "TD SYNNEX Direct" : v.tier === "shared" ? "TD SYNNEX Shared (DLT)" : (v.channel_label || v.channel)}</span>
          <span><strong>${v.display || v.name}</strong> <span class="muted">(${v.name}${(v.sources || []).length ? ` · in ${v.sources.join(", ")}` : ""})</span></span>
        </li>`)}</ul></div>`
        : html`<div class="muted">No TD SYNNEX line-card OEMs detected in this notice's title, description, files or summary line items.</div>`}
      ${gaps.length ? html`<div><div class="label" style="margin-bottom:6px">Not on TD SYNNEX line card</div>
        <ul class="reasons">${gaps.map((g) => html`<li>
          <span class="badge fail">Gap</span>
          <span><strong>${g.name}</strong>${g.note ? ` — ${g.note}` : ""}${(g.sources || []).length ? html` <span class="muted">(in ${g.sources.join(", ")})</span>` : ""}</span>
        </li>`)}</ul></div>` : ""}
    </div></section>`;
}

const SOURCING_CLASS = { all_sourceable: "okb", needs_second_distributor: "warnb", locked_channel: "fail", unknown: "muted" };

/** Dec 22: can Pardo buy everything this notice names? */
function sourcingLine(v) {
  if (!v || v.status === "unknown") return "";
  return html`<div class="row" style="align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">
    <span class="badge ${SOURCING_CLASS[v.status] || "muted"}">${v.label}</span><span class="small">${v.note}</span></div>`;
}

/** Contract value scoping ladder (Gap 5): an estimate only when a rung matches, never a made-up number. */
function valueCard(v) {
  const head = (r) => html`<div class="section-head"><h2>Contract value</h2>${r}</div>`;
  if (!v) return html`<section class="card">${head("")}<p class="muted small" style="margin:0">Not estimated yet.</p></section>`;
  const known = v.rung !== "unknown" && v.est_value_low != null;
  const h = v.history;
  return html`<section class="card">${head(html`<span class="label">${known ? `${v.est_value_confidence} confidence · ${RUNG[v.rung] || v.rung}` : "no estimate"}</span>`)}
    <div class="stack small" style="gap:6px">
      ${known ? html`<div class="${VALUE_CLASS[v.est_value_confidence] || ""}"><strong style="font-size:1.25em">${v.display}</strong></div>
          <div><span class="label">Basis</span> ${v.est_value_basis}</div>`
        : html`<div class="muted"><strong>Value unknown</strong></div>
          <div><span class="label">Needed</span> ${v.needed || "—"}</div>`}
      ${h ? html`<div class="warn"><span class="label">${h.label}</span> ${h.range}${h.span && h.span !== h.range ? ` (all awards ${h.span})` : ""} · ${num(h.n)} award${h.n === 1 ? "" : "s"}${h.why ? ` · ${h.why}` : ""}<div class="muted">${h.basis}</div></div>` : ""}
      ${v.note ? html`<div><span class="label">Cash to front</span> ${v.note.replace(/^Cash to front:\s*/i, "")}</div>` : ""}
      ${v.evidence && v.evidence.snippet ? html`<div class="muted">“${v.evidence.snippet}”</div>` : ""}
    </div></section>`;
}

const DL_KINDS = ["DUE", "QUESTIONS", "SITE_VISIT", "AMENDMENT_ACK", "ORAL", "OTHER"];
const DL_SOURCE = { sam: "SAM.gov", gpr: "Georgia GPR", watch: "SAM.gov (watcher)", gate: "document text", text: "document text", manual: "yours" };

function leftText(iso) {
  const ms = new Date(iso) - Date.now();
  if (ms <= 0) return "passed";
  const h = ms / 36e5;
  return h >= 48 ? `in ${Math.floor(h / 24)} days` : h >= 1 ? `in ${Math.floor(h)} h` : `in ${Math.max(1, Math.floor(ms / 6e4))} min`;
}

/** Deadline ladder (Gap 7): every dated obligation, alerts at 7d / 72h / 24h / 4h on Bid notices. */
function deadlinesCard(dl, noticeId) {
  const head = html`<div class="section-head"><h2>Deadlines</h2><span class="label">alerts 7d · 72h · 24h · 4h when labelled Bid</span></div>`;
  const act = (dl && dl.active) || [];
  const hist = (dl && dl.history) || [];
  const row = (d) => {
    const soon = new Date(d.at) - Date.now() < 864e5 && new Date(d.at) > Date.now();
    return html`<li style="margin:0 0 10px"><span class="label">${d.kind}</span> <strong class="${soon ? "danger" : ""}">${fmtFull(d.at)}</strong> · ${leftText(d.at)}
      <div class="small">${d.label || ""}${d.version > 1 ? html` <span class="warn">(changed · v${d.version})</span>` : ""}
        <span class="muted"> · ${DL_SOURCE[d.source] || d.source}${d.confidence === "LOW" ? "" : ` · ${d.confidence}`}</span>
        ${(d.confidence === "LOW" || /year corrected/.test(d.note || "")) && d.note ? html` <span class="warn">${d.note}</span>` : ""}
        ${(d.alerts || []).length ? html`<span class="muted"> · alerted ${d.alerts.map((a) => a.threshold).join(", ")}</span>` : ""}
        ${d.source === "manual" ? html` <button class="btn ghost sm" type="button" data-dl-clear="${d.kind}" data-dl-slot="${d.slot || ""}">Clear mine</button>` : ""}</div></li>`;
  };
  const form = html`<details style="margin-top:10px"><summary class="small">Add or change a deadline by hand (scans never overwrite it)</summary>
    <form class="stack small" data-dl-form="${noticeId}" style="margin-top:8px;gap:8px">
      <label>Kind <select name="kind">${DL_KINDS.map((k) => html`<option value="${k}">${k}</option>`)}</select></label>
      <label>When <input type="datetime-local" name="at" required></label>
      <label>Label <input type="text" name="label" maxlength="200" placeholder="optional, e.g. Bid bond to surety"></label>
      <div><button class="btn sm" type="submit">Save</button></div>
    </form></details>`;
  return html`<section class="card">${head}
    ${act.length ? html`<ul class="small" style="list-style:none;padding:0;margin:0">${act.map(row)}</ul>` : html`<p class="muted small" style="margin:0">No deadlines found yet.</p>`}
    ${hist.length ? html`<details style="margin-top:8px"><summary class="small">${hist.length} earlier / superseded</summary><ul class="small" style="list-style:none;padding:0;margin:6px 0 0">${hist.map((d) => html`<li class="muted"><span class="label">${d.kind} · ${d.status}</span> ${fmtFull(d.at)} · v${d.version} · ${DL_SOURCE[d.source] || d.source}${d.note ? ` · ${d.note}` : ""}</li>`)}</ul></details>` : ""}
    ${form}</section>`;
}

/** SAM amendment / cancellation watch (Gap 2) + your hand-entered due date / amendment number. */
function watchCard(w, noticeId) {
  const head = html`<div class="section-head"><h2>SAM.gov changes</h2><span class="row" style="gap:8px">${w && w.last_checked_at ? html`<span class="label">checked ${fmtWhen(w.last_checked_at)}</span>` : ""}
    <button class="btn ghost sm" type="button" data-watch-check="${noticeId}" title="Checks SAM.gov for a cancellation, amendment or new files now (about 3 requests)">Check SAM.gov now</button></span></div>`;
  const form = (w) => html`
    <details style="margin-top:10px"><summary class="small">Your own values (the watcher never overwrites these)</summary>
      <form class="stack small" data-manual="${noticeId}" style="margin-top:8px;gap:8px">
        <label>Due date (yours) <input type="datetime-local" name="deadline" value="${w && w.manual_deadline ? localInput(w.manual_deadline) : ""}"></label>
        <label>Amendment number (yours) <input type="number" min="0" max="999" name="amendment" value="${w && w.manual_amendment_number != null ? w.manual_amendment_number : ""}"></label>
        <div><button class="btn sm" type="submit">Save</button> <button class="btn ghost sm" type="button" data-manual-clear>Clear mine</button></div>
      </form></details>`;
  if (!w || !w.status) {
    return html`<section class="card">${head}<p class="muted small" style="margin:0">Not checked yet. Notices you label Interested, Research or Bid are checked on every scan; ones scoring Interested once a day.</p>${form(w)}</section>`;
  }
  const a = w.amendment || {};
  const cls = w.status === "UNKNOWN" || w.status === "CANCELLED" ? "danger" : w.status === "CHANGED" ? "warn" : "muted";
  const ev = (w.events || []).slice(0, 5);
  return html`<section class="card">${head}
    <div class="stack small" style="gap:6px">
      <div class="${cls}"><strong>${w.status}</strong> · ${WATCH_STATUS[w.status] || ""}</div>
      ${w.status === "UNKNOWN" ? html`<div class="danger">${w.status_detail}</div>` : ""}
      ${w.status === "GONE" ? html`<div class="muted">${w.status_detail}</div>` : ""}
      ${w.status === "CANCELLED" && w.cancelled_at ? html`<div class="danger">First seen cancelled ${fmtWhen(w.cancelled_at)}${w.cancel_reason ? ` · ${w.cancel_reason}` : ""}</div>` : ""}
      ${w.archived ? html`<div class="muted">Archived on SAM.gov${w.archived_at ? ` (seen ${fmtWhen(w.archived_at)})` : ""}. Archived alone does not mean cancelled.</div>` : ""}
      <div><span class="label">Amendment</span> ${a.number != null ? num(a.number) : "—"}
        ${a.source === "manual" ? `(yours; SAM shows ${a.sam_number ?? "—"})` : a.verify ? `(${num(a.number)} SAM modify versions counted, no numbered amendment seen: verify)` : a.source ? `(from ${a.source === "attachment" ? "attachment names" : "the title"})` : ""}</div>
      <div><span class="label">SAM due date</span> ${w.sam_deadline ? fmtFull(w.sam_deadline) : "—"}${w.deadline_confidence === "LOW" ? html` <span class="warn">(${w.deadline_note})</span>` : ""}
        ${w.manual_deadline ? html` · <strong>yours: ${fmtFull(w.manual_deadline)}</strong>` : ""}</div>
      <div class="muted">${num(w.versions)} SAM versions · ${num(w.attachments)} attachments</div>
      ${ev.length ? html`<ul class="reasons">${ev.map((e) => html`<li><span class="label">${fmtWhen(e.created_at)}${e.revalidate ? " · RE-VALIDATION REQUIRED" : " · logged"}</span>
        ${(e.diffs || []).map((d) => html`<div>${d.text}</div>`)}</li>`)}</ul>` : ""}
    </div>${form(w)}</section>`;
}

const CATS = [
  ["naics", "NAICS code"], ["psc", "Product/service code"], ["kw", "Keywords"], ["sa", "Set-aside"],
  ["type", "Notice type"], ["geo", "Location"],
];

function category(text, pts) {
  if (/^NAICS/.test(text)) return "naics";
  if (/^PSC/.test(text)) return "psc";
  if (pts < 0) return "neg";
  if (/in (title|description)$|in documents \(\d+x\)$/.test(text)) return "kw";
  if (/^(set-aside|No set-aside)/.test(text)) return "sa";
  if (/remote|location|place of performance|named in text|contracting office|delivery-only|lane's states|ZIP/.test(text)) return "geo";
  return "type";
}

function breakdown(score) {
  const reasons = score.reasons || [];
  const rejected = reasons.filter((r) => r.startsWith("REJECTED"));
  const capped = reasons.find((r) => r.startsWith("(keywords capped"));
  const parsed = reasons.map(parseReason).filter((x) => x.pts !== null);
  const sums = Object.fromEntries([...CATS.map(([k]) => [k, 0]), ["neg", 0]]);
  for (const x of parsed) sums[category(x.text, x.pts)] += x.pts;
  if (capped) sums.kw = Math.min(sums.kw, Number((/(\d+)/.exec(capped) || [0, 40])[1]));
  const pos = CATS.reduce((a, [k]) => a + Math.max(0, sums[k]), 0);
  const scale = Math.max(100, pos);
  const pct = (v) => `${(100 * Math.abs(v) / scale).toFixed(2)}%`;
  return html`
    ${rejected.map((r) => html`<div class="note" style="border-color:oklch(62% .24 25 / .5);margin-bottom:12px"><strong class="danger">Rejected:</strong> ${r.replace(/^REJECTED \([^)]*\):\s*/, "")} <span class="label">(${REJECT[score.rejected_by] || score.rejected_by})</span></div>`)}
    <div class="bar" role="img" aria-label="Points added: ${Math.round(pos)}">
      ${CATS.filter(([k]) => sums[k] > 0).map(([k, label]) => html`<span class="seg-${k}" style="width:${pct(sums[k])}" title="${label}: +${sums[k]}"></span>`)}
    </div>
    ${sums.neg < 0 ? html`<div class="bar" style="margin-top:6px;background:transparent" role="img" aria-label="Points removed: ${-sums.neg}"><span class="seg-neg" style="width:${pct(sums.neg)}" title="Penalties: ${sums.neg}"></span></div>` : ""}
    <div class="legend">
      ${CATS.filter(([k]) => sums[k]).map(([k, label]) => html`<span><i class="seg-${k}"></i>${label} ${sums[k] > 0 ? "+" : ""}${sums[k]}</span>`)}
      ${sums.neg ? html`<span><i class="seg-neg"></i>Penalties ${sums.neg}</span>` : ""}
      <span class="tabular" style="color:var(--foreground)">= ${Math.round(score.score)} ${pos - (-sums.neg) > 100 ? "(capped at 100)" : ""}</span>
    </div>
    <ul class="reasons" style="margin-top:14px">
      ${reasons.filter((r) => !r.startsWith("REJECTED")).map((r) => {
        const x = parseReason(r);
        return html`<li><span class="pts ${x.pts < 0 ? "neg" : ""}">${x.pts === null ? "" : (x.pts > 0 ? "+" : "") + x.pts}</span><span>${x.text}</span></li>`;
      })}
    </ul>`;
}

function size(n) {
  if (!n) return "";
  return n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`;
}

const DOC_STATUS = {
  ok: ["okb", "Read"], no_text: ["warnb", "No text (scanned?)"], skipped: ["muted", "Skipped"],
  error: ["fail", "Couldn't read"], link: ["muted", "Link"],
};

function documentsCard(docs, check, source) {
  const read = docs.filter((x) => x.status === "ok");
  const head = html`<div class="section-head"><h2>Documents</h2><span class="label">${check
    ? `${read.length} of ${docs.length} read · ${fmtWhen(check.checked_at)}` : "not read yet"}</span></div>`;
  if (!check && source === "gpr") {
    return html`<section class="card">${head}${empty("GPR files are not downloaded.",
      "Open the registry page for the file list. Many packages live on another portal. The scanner records that link and does not log in.")}</section>`;
  }
  if (!check) {
    return html`<section class="card">${head}${empty("Attachments not read yet.",
      "Each scan reads the attachments of likely matches (statement of work, drawings, Q&A) and scores their text. Open it on SAM.gov meanwhile.")}</section>`;
  }
  if (!docs.length) {
    return html`<section class="card">${head}${empty("No attachments on SAM.gov.",
      check.status === "error" ? `Last check failed: ${check.detail || "error"}` : "This notice has no files attached.")}</section>`;
  }
  return html`<section class="card">${head}
    <ul class="reasons docs">${docs.map((x) => {
      const [cls, txt] = DOC_STATUS[x.status] || ["muted", x.status];
      return html`<li><span class="badge ${cls}">${txt}</span><span>
        <a href="${x.url}" target="_blank" rel="noopener noreferrer">${x.name || (x.kind === "link" ? x.url : "Attachment")}</a>
        <span class="small muted"> ${[x.file_type && x.file_type !== "link" ? x.file_type.toUpperCase() : "", size(x.size),
          x.chars ? `${x.chars.toLocaleString()} characters` : "", x.detail || ""].filter(Boolean).join(" · ")}</span></span></li>`;
    })}</ul>
    ${read.length ? html`<button class="btn ghost sm" data-doctext style="margin-top:12px">Show document text</button>
      <div class="desc" id="doctext" hidden style="margin-top:12px"></div>` : ""}
  </section>`;
}

/** Dec 22: a price anchor beside the line items, from award history already
 * loaded (likely incumbent and recent comps). Facts only; nothing estimated. */
function priceAnchor(intel, comps) {
  const parts = [];
  const inc = intel && Array.isArray(intel.incumbent) ? intel.incumbent[0] : null;
  if (inc && inc.obligated != null) {
    parts.push(html`<li>Likely incumbent ${inc.name || "unknown"}: ${usd(inc.obligated)}${inc.offers != null ? ` with ${inc.offers} offer${inc.offers === 1 ? "" : "s"}` : ""} <span class="muted">(${inc.confidence || "unrated"} confidence)</span></li>`);
  }
  if (comps && comps.median_amount != null && comps.count) {
    const amts = (comps.items || []).map((c) => c.amount).filter((a) => a != null);
    const range = amts.length > 1 ? ` (${usd(Math.min(...amts))} to ${usd(Math.max(...amts))} in the ones shown)` : "";
    parts.push(html`<li>Similar awards: median ${usd(comps.median_amount)} of ${comps.count}${range}</li>`);
  }
  return parts.length ? html`<ul class="plain">${parts}</ul><div class="small muted">Whole-award totals from USAspending, not unit prices. Check named part numbers on GSA Advantage too.</div>` : "";
}

function summaryCard(sm, noticeId, anchor = "") {
  const head = (extra = "") => html`<div class="section-head"><h2>What this job is</h2>${extra}</div>`;
  if (!sm || !sm.enabled) return "";
  const it = sm.item;
  const btn = (label) => html`<button class="btn ghost sm" data-summarize="${noticeId}">${label}</button>`;
  if (!it || (it.error && !it.summary)) {
    return html`<section class="card summary-card">${head()}
      <p class="muted" style="margin:0 0 12px">${it && it.error ? `Couldn't write it last time (${it.error}).` : "No plain-English summary yet. Matches get one automatically after their documents are read."}</p>
      ${btn("Explain this job in plain English")}</section>`;
  }
  const s = it.summary;
  const list = (xs) => (xs && xs.length ? html`<ul class="plain">${xs.map((x) => html`<li>${x}</li>`)}</ul>` : html`<p class="muted" style="margin:0">None mentioned.</p>`);
  const row = (label, body) => html`<div class="srow"><div class="label">${label}</div><div>${body}</div></div>`;
  return html`<section class="card summary-card">${head(btn("Rewrite"))}
    <p class="lede">${s.one_sentence}</p>
    ${row("The job", list(s.the_job))}
    ${row("Where", s.where)}
    ${row("When", s.when)}
    ${row("How big", s.how_big)}
    ${row("Who can bid", s.who_can_bid)}
    ${row("What to send", list(s.what_to_send))}
    ${row("Watch out", list(s.watch_out))}
    ${row("Fit for Pardo", s.fit_for_pardo)}
    ${s.line_items && s.line_items.length ? row("Line items", html`<ul class="plain">${s.line_items.map((x) => html`<li>${x.item} · qty ${x.quantity}</li>`)}</ul>`) : ""}
    ${s.line_items && s.line_items.length && anchor ? row("Price anchor", anchor) : ""}
    ${s.brand_or_equal && s.brand_or_equal !== "not stated" ? row("Brand", s.brand_or_equal) : ""}
    ${s.sourcing_clauses && s.sourcing_clauses.length ? row("Sourcing rules", list(s.sourcing_clauses)) : ""}
    ${s.delivery && s.delivery !== "not stated" ? row("Delivery", s.delivery) : ""}
    ${s.warranty && s.warranty !== "not stated" ? row("Warranty", s.warranty) : ""}
    ${blockerRow(s.blockers, row)}
    ${s.jargon && s.jargon.length ? row("Words to know", html`<dl class="jargon">${s.jargon.map((t) => html`<div><dt>${t.term}</dt><dd>${t.meaning}</dd></div>`)}</dl>`) : ""}
    <p class="small muted" style="margin:12px 0 0">Written by ${it.model} from the notice${it.doc_chars ? ` and ${it.doc_chars.toLocaleString()} characters of attachments` : ""} · ${fmtWhen(it.created_at)}. Check the real documents before you bid.</p>
  </section>`;
}

function blockerRow(b, row) {
  if (!b) return "";
  const out = [];
  if (b.clearance_required) out.push(`Security clearance required${b.clearance_quote ? `: “${b.clearance_quote}”` : ""}`);
  if (b.restricted_vehicle) out.push(`Only ${b.restricted_vehicle} holders can bid`);
  if (b.locked_channel) out.push(`Only the maker's authorized partners can sell it${b.locked_channel_quote ? `: “${b.locked_channel_quote}”` : ""}`);
  if (b.bonding_required) out.push("A bond is required");
  if (b.taa_required) out.push("Trade Agreements Act products only");
  if (b.section_889) out.push("Section 889 applies");
  return out.length ? row("Blockers found", html`<ul class="plain">${out.map((x) => html`<li>${x}</li>`)}</ul>`) : "";
}

function money(v) {
  if (v == null || isNaN(v)) return "—";
  const a = Math.abs(v);
  if (a >= 1e9) return `$${(v / 1e9).toFixed(1)}B`;
  if (a >= 1e6) return `$${(v / 1e6).toFixed(a >= 1e7 ? 0 : 1)}M`;
  if (a >= 1e3) return `$${Math.round(v / 1e3)}K`;
  return `$${Math.round(v)}`;
}

function awardYears(a) {
  const y = (d) => (d ? d.slice(0, 4) : "?");
  return a.start || a.end ? `${y(a.start)}–${y(a.end)}` : "";
}

function awardRow(a) {
  return html`<li><span class="pts">${money(a.amount)}</span><span>
    ${a.recipient_url ? html`<a href="${a.recipient_url}" target="_blank" rel="noopener noreferrer">${a.recipient || "Unknown"}</a>` : a.recipient || "Unknown"}
    <span class="small muted"> · ${awardYears(a)}${a.state ? ` · ${a.state}` : ""}${a.url ? html` · <a href="${a.url}" target="_blank" rel="noopener noreferrer">${a.award_id}</a>` : ` · ${a.award_id || ""}`}</span>
    ${a.description ? html`<div class="small muted award-desc">${a.description}</div>` : ""}</span></li>`;
}

function awardsCard(aw, noticeId, intel, comps) {
  const btn = (label) => html`<button class="btn ghost sm" data-awards="${noticeId}">${label}</button>`;
  const head = (extra = "") => html`<div class="section-head"><h2>Who won this before</h2>${extra}</div>`;
  if (intel && intel.status === "not applicable") {
    return html`<section class="card awards-card">${head()}${intelSection(intel)}</section>`;
  }
  if (!aw || (aw.error && !aw.result)) {
    return html`<section class="card awards-card">${head()}
      <p class="muted" style="margin:0 0 12px">${aw && aw.error ? `Couldn't look it up last time (${aw.error}).` : "Not looked up yet. Each scan looks up past awards for open matches."}</p>
      ${btn("Look up past awards")}</section>`;
  }
  const r = aw.result, off = r.office, sim = r.similar;
  const rated = intel && "incumbent" in intel;
  const cur = rated ? null : r.likely_current;     // rated incumbents (with a confidence) replace the old, unrated hint
  const range = (st) => (st ? html`typical <strong>${money(st.median)}</strong>${st.n >= 4 ? html` <span class="muted">(middle half ${money(st.p25)}–${money(st.p75)})</span>` : ""}` : "");
  const pct = sim && sim.count ? Math.round((100 * sim.sdvosb_count) / sim.count) : 0;
  return html`<section class="card awards-card">${head(html`<span class="row" style="gap:8px">${recompeteBadge(intel && intel.recompete_watch)}${btn("Refresh")}</span>`)}
    ${compsTable(comps)}
    ${intelSection(intel)}
    ${cur ? html`<div class="note incumbent"><div class="label primary">Possibly the current contract <span class="muted">(confidence not rated yet — press Refresh)</span></div>
      <div style="margin-top:6px"><strong>${cur.recipient}</strong> · ${money(cur.amount)} · ${awardYears(cur)}
        ${cur.url ? html` · <a href="${cur.url}" target="_blank" rel="noopener noreferrer">${cur.award_id}</a>` : ""}</div>
      <div class="small muted" style="margin-top:4px">It ${cur.why}. If this notice is the recompete, they're the incumbent.</div></div>` : ""}

    <div class="srow"><div class="label">This buying office</div><div>
      ${!off ? html`<span class="muted">The solicitation number doesn't show an office code, so this part is skipped.</span>`
        : off.count ? html`<p style="margin:0 0 8px">${off.more ? "100+" : off.count} contract${off.count === 1 ? "" : "s"} for NAICS ${r.naics} from office <span class="tabular">${off.code}</span>${off.name ? ` (${off.name})` : ""} in ${r.years} years${off.amounts ? html`, ${range(off.amounts)}` : ""}.</p>
          <ul class="reasons awards">${off.awards.slice(0, 6).map(awardRow)}</ul>
          ${off.awards.length > 6 ? html`<details><summary class="small">${off.awards.length - 6} more</summary><ul class="reasons awards">${off.awards.slice(6).map(awardRow)}</ul></details>` : ""}`
        : html`<span class="muted">No NAICS ${r.naics} contracts from office <span class="tabular">${off.code}</span> in ${r.years} years. They may be new to this work, or they bought it under another code.</span>`}
    </div></div>

    ${sim ? html`<div class="srow"><div class="label">Same kind of work</div><div>
      ${sim.count ? html`<p style="margin:0 0 8px">${num(sim.count)} contracts for ${sim.label.replace(/^NAICS \d+ work/, "this work")} in ${r.years} years.
          ${sim.amounts ? html`Recent ones: ${range(sim.amounts)}.` : ""}
          <strong>${num(sim.sdvosb_count)}</strong> (${pct}%) went to service-disabled veteran-owned businesses.</p>
        ${sim.top_winners.length ? html`<div class="label" style="margin:10px 0 4px">Who wins most</div>
          <ol class="winners">${sim.top_winners.map((w) => html`<li>${w.url ? html`<a href="${w.url}" target="_blank" rel="noopener noreferrer">${w.name}</a>` : w.name} <span class="small muted">${money(w.amount)}</span></li>`)}</ol>` : ""}
        <details style="margin-top:8px"><summary class="small">Most recent awards</summary><ul class="reasons awards">${sim.awards.map(awardRow)}</ul></details>`
        : html`<span class="muted">No contracts found for ${sim.label} in ${r.years} years.</span>`}
    </div></div>` : ""}
    <p class="small muted" style="margin:12px 0 0">From <a href="https://www.usaspending.gov" target="_blank" rel="noopener noreferrer">USAspending.gov</a> (federal contract awards, NAICS ${r.naics}, ${r.period.start_date} to ${r.period.end_date}) · looked up ${fmtWhen(aw.fetched_at)}. Amounts are what was obligated, including options used so far.</p>
  </section>`;
}

function jevCard(j) {
  const active = j && j.mode === "active";
  const head = html`<div class="section-head"><h2>Jev second opinion</h2><span class="label">${active ? "active" : "test mode"}</span></div>`;
  if (!j) return html`<section class="card">${head}${empty("Not assessed yet.", "Jev rates notices after their documents are read, each scan.")}</section>`;
  if (j.error) return html`<section class="card">${head}<p class="small muted" style="margin:0">Jev couldn't assess this one: ${j.error}</p></section>`;
  const pct = (v) => (v == null ? "—" : `${Math.round(v * 100)}%`);
  const cls = j.fit >= 60 ? "okb" : j.fit >= 40 ? "warnb" : "muted";
  const lines = { flooring: "Flooring", cloud_it: "Cloud & IT", other: "Other work" };
  return html`<section class="card">${head}
    <dl class="facts">
      <div><dt>Fit for Pardo</dt><dd><span class="badge ${cls}">${Math.round(j.fit)} / 100</span></dd></div>
      <div><dt>Mainly</dt><dd>${lines[j.line] || j.line || "—"}</dd></div>
      <div><dt>Flooring is the main work</dt><dd>${pct(j.flooring_main)}</dd></div>
      <div><dt>Remote-capable IT</dt><dd>${pct(j.it_remote)}</dd></div>
    </dl>
    <p class="small muted" style="margin:10px 0 0">${j.model} · ${fmtWhen(j.assessed_at)} · read ${j.doc_chars ? `${j.doc_chars.toLocaleString()} characters of documents` : "no documents"}. ${active ? "Fit 75+ raises a notice to Interested; under 25 drops it." : "Shown for comparison; not part of the score yet."}</p>
  </section>`;
}

function spark(hist) {
  if (hist.length < 2) return "";
  const W = 300, H = 64, pad = 4;
  const xs = hist.map((_, i) => pad + (i * (W - 2 * pad)) / (hist.length - 1));
  const ys = hist.map((h) => H - pad - ((Math.max(0, Math.min(100, h.score)) / 100) * (H - 2 * pad)));
  const line = xs.map((x, i) => `${i ? "L" : "M"}${x.toFixed(1)},${ys[i].toFixed(1)}`).join(" ");
  const y50 = H - pad - 0.5 * (H - 2 * pad);
  return html`<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Score over time">
    <line class="th" x1="0" x2="${W}" y1="${y50}" y2="${y50}"/>
    <path class="area" d="${line} L${xs[xs.length - 1]},${H} L${xs[0]},${H} Z"/><path class="line" d="${line}"/></svg>`;
}

function changeLine(c) {
  if (c.field === "description") return html`<li class="change">Description text changed</li>`;
  const fmt = (v) => (c.field === "response_deadline" && v ? fmtFull(v) : v || "none");
  return html`<li class="change">${c.label}: <span class="from">${fmt(c.from)}</span> → <strong>${fmt(c.to)}</strong></li>`;
}

// ------------------------------------------------- Staged actions ---

/** Work a bot staged on this lead for Julio's OK (Approvals). Shown on top while any waits. */
function stagedCard(items) {
  const waiting = items.filter((a) => a.waiting_on_julio).length;
  return html`<section class="card staged-card" id="staged-actions">
    <div class="section-head"><h2>Staged actions</h2>
      <span class="label">${waiting ? `${waiting} waiting on you` : `${items.length} decided`}</span></div>
    <p class="small muted" style="margin:0">Approving sends nothing by itself. The bot that owns it does the send and logs it.</p>
    ${items.map((a) => actionBlock(a, { withLead: false }))}
  </section>`;
}

// ------------------------------------------------- Outreach & Quotes ---
const OC_ROLES = ["Installer", "Supplier", "Teaming", "Buyer"];
const OC_STATUSES = ["Sent", "Waiting", "Replied", "Quoted", "Blocked", "No-bid", "Selected"];
const OC_FIELDS = ["company", "contact_name", "email", "role", "ask", "status", "quote_price", "net_terms",
  "flags", "waiting_on", "next_step", "follow_up"];
const ocOpen = new Set();          // contact rows left expanded, kept across re-renders
const ocYmd = new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" });
const ocSlug = (s) => String(s || "").toLowerCase().replace(/[^a-z]+/g, "-");
const ocOverdue = (c) => c.follow_up_at && c.status !== "No-bid" && new Date(c.follow_up_at) < Date.now();

/** Value an edit form starts with, so only changed fields are sent. */
function ocValue(c, k) {
  if (!c) return k === "flags" ? [] : k === "role" ? "Supplier" : k === "status" ? "Sent" : "";
  if (k === "flags") return c.flags || [];
  if (k === "quote_price") return c.quote_price == null ? "" : String(c.quote_price);
  if (k === "follow_up") return c.follow_up_at ? ocYmd.format(new Date(c.follow_up_at)) : "";
  return c[k] ?? "";
}

function ocForm(c, noticeId) {
  const v = (k) => { const x = ocValue(c, k); return Array.isArray(x) ? x.join(", ") : x; };
  const sel = (name, opts) => html`<select class="input" name="${name}">${opts.map((o) => html`<option value="${o}" ${o === v(name) ? raw("selected") : ""}>${o}</option>`)}</select>`;
  const txt = (name, label, max, ph = "", type = "text") => html`<label>${label} <input class="input" type="${type}" name="${name}" maxlength="${max}" value="${v(name)}" placeholder="${ph}"></label>`;
  return html`<form class="oc-form small" data-oc-form="${c ? c.id : "new"}" data-notice="${noticeId}">
    ${txt("company", "Company", 200, "e.g. Dell Federal")}
    ${txt("contact_name", "Contact", 200, "name")}
    ${txt("email", "Email", 254, "name@company.com", "email")}
    <label>Role ${sel("role", OC_ROLES)}</label>
    ${txt("ask", "Ask", 300, "e.g. 3x Multi-user AutoCAD")}
    <label>Status ${sel("status", OC_STATUSES)}</label>
    <label>Quote ($) <input class="input" type="number" name="quote_price" min="0" step="0.01" value="${v("quote_price")}"></label>
    ${txt("net_terms", "Terms", 64, "e.g. Net 30")}
    ${txt("flags", "Flags (comma-separated)", 400, "Competitor risk, Not onboarded")}
    ${txt("waiting_on", "Waiting on", 300, "who has the ball")}
    ${txt("next_step", "Next step", 300, "e.g. call Scott")}
    <label>Follow up on <input class="input" type="date" name="follow_up" value="${v("follow_up")}"></label>
    <div class="oc-actions"><button class="btn sm" type="submit">${c ? "Save changes" : "Add contact"}</button></div>
  </form>`;
}

/** Only what changed (edit) or what was filled in (new). Empty = null clears it. */
function ocBody(form, c) {
  const f = new FormData(form), body = {};
  for (const k of OC_FIELDS) {
    let val = String(f.get(k) ?? "").trim();
    if (k === "flags") val = val ? val.split(",").map((s) => s.trim()).filter(Boolean) : [];
    if (c && JSON.stringify(val) === JSON.stringify(ocValue(c, k))) continue;
    if (!c && (val === "" || (Array.isArray(val) && !val.length))) continue;
    body[k] = val === "" ? null : val;
  }
  return body;
}

function ocTimeline(c) {
  const ms = c.messages || [];
  return html`<ol class="oc-timeline small">${ms.length ? ms.map((m) => html`<li class="${m.direction}">
      <span class="tabular muted">${fmtWhen(m.sent_at)}</span>
      <span class="oc-dir" title="${m.direction}">${m.direction === "inbound" ? "↙ in" : "↗ out"}</span>
      <span class="oc-sum">${m.summary}</span>
      ${m.outlook_thread_id ? html`<span class="tabular muted oc-thread" title="Outlook thread ${m.outlook_thread_id}">${m.outlook_thread_id}</span>` : ""}
      <span class="muted">${m.created_by}</span></li>`)
    : html`<li class="muted">No emails logged yet.</li>`}</ol>`;
}

function ocRow(c, noticeId) {
  const open = ocOpen.has(c.id), late = ocOverdue(c);
  return html`<tr class="oc-row" data-oc-row="${c.id}">
      <td data-th="Who & role"><strong>${c.company}</strong> <span class="badge muted">${c.role}</span>
        ${c.contact_name || c.email ? html`<div class="small muted">${c.contact_name || ""}${c.contact_name && c.email ? " · " : ""}${c.email ? html`<a href="mailto:${c.email}">${c.email}</a>` : ""}</div>` : ""}</td>
      <td data-th="Ask">${c.ask || html`<span class="muted">—</span>`}</td>
      <td data-th="Status"><span class="badge oc-status os-${ocSlug(c.status)}">${c.status}</span></td>
      <td data-th="Quote & terms">${c.quote_display || c.net_terms ? html`<span class="tabular">${c.quote_display || ""}</span>${c.net_terms ? html` <span class="muted">${c.net_terms}</span>` : ""}` : html`<span class="muted">—</span>`}
        ${(c.flags || []).length ? html`<div class="oc-flags">${c.flags.map((f) => html`<span class="badge warnb">⚑ ${f}</span>`)}</div>` : ""}</td>
      <td data-th="Waiting on / next">${c.waiting_on ? html`<div>Waiting on ${c.waiting_on.replace(/^\s*waiting\s+on\s*:?\s*/i, "")}</div>` : ""}
        ${c.next_step || c.follow_up_display ? html`<div class="small">${c.next_step || ""}${c.follow_up_display ? html` <span class="${late ? "danger oc-late" : "muted"}">${late ? "OVERDUE · " : "by "}${c.follow_up_display}</span>` : ""}</div>` : ""}
        ${!c.waiting_on && !c.next_step && !c.follow_up_display ? html`<span class="muted">—</span>` : ""}</td>
      <td data-th="" class="oc-ctl"><button class="btn ghost sm" type="button" data-oc-toggle="${c.id}" aria-expanded="${open ? "true" : "false"}">${open ? "▾" : "▸"} ${c.message_count || 0} email${c.message_count === 1 ? "" : "s"}</button></td>
    </tr>
    <tr class="oc-detail" data-oc-detail="${c.id}" ${open ? "" : raw("hidden")}><td colspan="6">
      ${ocTimeline(c)}
      <details class="oc-sub"><summary class="small">Log an email</summary>
        <form class="oc-form small" data-oc-msg="${c.id}">
          <label>Direction <select class="input" name="direction"><option value="outbound">↗ outbound (we sent)</option><option value="inbound">↙ inbound (their reply)</option></select></label>
          <label class="wide">Summary (one sentence) <input class="input" name="summary" maxlength="500" required></label>
          <label>Outlook thread id <input class="input" name="outlook_thread_id" maxlength="512"></label>
          <label>Sent at <input class="input" type="datetime-local" name="sent_at"></label>
          <div class="oc-actions"><button class="btn sm" type="submit">Log email</button></div>
        </form></details>
      <details class="oc-sub"><summary class="small">Edit this contact</summary>${ocForm(c, noticeId)}</details>
      <p class="small muted" style="margin:6px 0 0">Added by ${c.created_by} ${fmtWhen(c.created_at)}${c.updated_by && c.updated_at !== c.created_at ? ` · last change ${c.updated_by} ${fmtWhen(c.updated_at)}` : ""}</p>
    </td></tr>`;
}

/** Outreach & Quotes: one line on what blocks the bid, then one row per contact. */
function outreachCard(o, s, noticeId) {
  const contacts = (o && o.contacts) || [], gate = o && o.gate;
  const nd = s && s.next_deadline;
  const late = nd && nd.overdue;
  return html`<section class="card outreach-card" id="outreach">
    <div class="section-head"><h2>Outreach &amp; Quotes</h2><span class="label">${contacts.length} contact${contacts.length === 1 ? "" : "s"}</span></div>
    <div class="oc-line ${late ? "late" : ""}"><span class="label">Waiting on / kill gate</span>
      <div>${s ? s.line : "No outreach logged yet."}</div>
      ${gate && gate.note ? html`<div class="small muted">Gate: ${gate.note}</div>` : ""}</div>
    ${contacts.length ? html`<div class="oc-wrap"><table class="oc-table">
      <thead><tr><th>Who &amp; role</th><th>Ask</th><th>Status</th><th>Quote &amp; terms</th><th>Waiting on / next step</th><th></th></tr></thead>
      <tbody>${contacts.map((c) => ocRow(c, noticeId))}</tbody></table></div>`
    : html`<p class="muted small" style="margin:10px 0 0">No contacts yet. Bots log installers, suppliers, teaming partners and the buyer here, with every email.</p>`}
    <div class="row" style="margin-top:12px;gap:8px;align-items:flex-start">
      <details class="oc-sub"><summary class="small">Add a contact</summary>${ocForm(null, noticeId)}</details>
      <details class="oc-sub"><summary class="small">Set the kill gate</summary>
        <form class="oc-form small" data-oc-gate>
          <label>Kill gate <input class="input" type="datetime-local" name="at" value="${gate && gate.kill_gate_at ? localInput(gate.kill_gate_at) : ""}"></label>
          <label class="wide">Note <input class="input" name="note" maxlength="300" value="${(gate && gate.note) || ""}" placeholder="e.g. no-bid unless 2 of 3 quotes are in"></label>
          <div class="oc-actions"><button class="btn sm" type="submit">Save gate</button>
            ${gate ? html`<button class="btn ghost sm" type="button" data-oc-gate-clear>Clear gate</button>` : ""}</div>
        </form></details>
    </div>
  </section>`;
}

function wireOutreach(el, noticeId, contacts, rerender) {
  const card = el.querySelector(".outreach-card");
  if (!card) return;
  const base = `/opportunities/${encodeURIComponent(noticeId)}/outreach`;
  const done = (msg) => { toast(msg); rerender(); };
  const fail = (err) => toast(err.message, { error: true });
  card.addEventListener("click", async (e) => {
    const t = e.target.closest("[data-oc-toggle]");
    if (t) {
      const id = Number(t.dataset.ocToggle), row = card.querySelector(`[data-oc-detail="${id}"]`);
      const open = row.hidden;
      row.hidden = !open;
      if (open) ocOpen.add(id); else ocOpen.delete(id);
      t.setAttribute("aria-expanded", String(open));
      t.textContent = t.textContent.replace(/^[▸▾]/, open ? "▾" : "▸");
      return;
    }
    if (e.target.closest("[data-oc-gate-clear]")) {
      try { await put(`${base}/gate`, { kill_gate_at: null, note: null }); done("Kill gate cleared"); } catch (err) { fail(err); }
    }
  });
  card.addEventListener("submit", async (e) => {
    const form = e.target;
    e.preventDefault();
    const btn = form.querySelector("[type=submit]");
    btn.disabled = true;
    try {
      if (form.dataset.ocForm === "new") {
        await post(base, ocBody(form, null));
        done("Contact added");
      } else if (form.dataset.ocForm) {
        const id = Number(form.dataset.ocForm);
        const c = contacts.find((x) => x.id === id);
        const body = ocBody(form, c);
        if (!Object.keys(body).length) { toast("Nothing changed"); btn.disabled = false; return; }
        await patch(`${base}/${id}`, body);
        done("Saved");
      } else if (form.dataset.ocMsg) {
        const f = new FormData(form), at = f.get("sent_at");
        const body = { direction: f.get("direction"), summary: String(f.get("summary") || "").trim() };
        const thread = String(f.get("outlook_thread_id") || "").trim();
        if (thread) body.outlook_thread_id = thread;
        if (at) body.sent_at = new Date(at).toISOString();
        ocOpen.add(Number(form.dataset.ocMsg));
        await post(`${base}/${form.dataset.ocMsg}/messages`, body);
        done("Email logged");
      } else if (form.hasAttribute("data-oc-gate")) {
        const f = new FormData(form), at = f.get("at");
        await put(`${base}/gate`, { kill_gate_at: at ? new Date(at).toISOString() : null, note: String(f.get("note") || "").trim() || null });
        done("Kill gate saved");
      }
    } catch (err) { fail(err); btn.disabled = false; }
  });
}

// ---- Dec 26 layout: summary box, drafts, details folded ----

/** A folded group of the old cards. Opens by itself only when something in it waits on Julio. */
function fold(title, body, { open = false } = {}) {
  return html`<details class="fold card"${open ? raw(" open") : ""}><summary><h2>${title}</h2>
    <span class="small muted">${open ? "" : "Show"}</span></summary><div class="stack fold-body" style="gap:24px">${body}</div></details>`;
}

const DRAFT_STATE = { draft: "drafting", ready: "ready for your mailbox", in_mailbox: "in your mailbox", skipped: "skipped",
  approved: "approved, waiting to send", small_reply: "small reply, waiting to send", sending: "sending", sent: "sent", send_failed: "send failed" };

function daysLeft(iso) {
  if (!iso) return "";
  const d = Math.ceil((new Date(iso) - Date.now()) / 864e5);
  return d < 0 ? "past due" : d === 0 ? "due today" : d === 1 ? "1 day left" : `${d} days left`;
}

function firstLine(text, n = 220) {
  const t = String(text || "").trim().split(/\n+/)[0] || "";
  return t.length > n ? `${t.slice(0, n - 1)}…` : t;
}

/** Dec 26: how big the contract is, from the scanner's value ladder. Never a guess:
 *  no estimate says "not listed", and past awards are labeled as past awards. */
function valueLine(v) {
  const known = v && v.rung !== "unknown" && v.est_value_low != null;
  if (known) return html`<span><strong>${v.display}</strong> <span class="small muted">· ${v.est_value_confidence} confidence${v.est_value_basis ? ` · ${v.est_value_basis}` : ""}</span></span>`;
  const h = v && v.history;
  return html`<span><span class="muted">Not listed in the notice</span>${h ? html`<br><span class="small">Past awards: ${h.range} (${h.n} award${h.n === 1 ? "" : "s"})</span>` : ""}</span>`;
}

/** The six lines, same on every contract: what, value, due, blockers, next step, drafts. */
function summaryBox(wr, value) {
  const blockers = wr.open_blockers || [];
  const c = wr.draft_counts || {};
  const how = { portal: "Submit on the portal", email: "Submit by email", hard_copy: "Mail a hard copy" }[wr.submission_method];
  const what = firstLine(wr.requirements) || null;
  return html`
    <div class="section-head"><h2 id="cs-h">Summary${blockers.length ? " · blocked" : ""}</h2>
      ${blockers.length ? html`<span class="badge fail">${blockers.length} ${blockers.length === 1 ? "blocker" : "blockers"}</span>` : ""}</div>
    <ol class="summary-lines">
      <li><span class="label">What</span>
        <span>${what || html`<span class="muted">Not written yet. BidSculper's requirements list goes here.</span>`}</span></li>
      <li><span class="label">Value</span>${valueLine(value)}</li>
      <li><span class="label">Due</span>
        <span>${wr.due_et_display ? html`${wr.due_et_display} · ${daysLeft(wr.due_at)}` : html`<span class="muted">No due date found</span>`}
          ${how ? html`<br><span class="small">${how}${wr.submission_detail ? `: ${wr.submission_detail}` : ""}.</span>` : ""}</span></li>
      <li><span class="label">Blockers</span>
        ${blockers.length ? html`<ul class="blocker-list">${blockers.map((b) => html`<li>${b.text}${b.owner ? html` <span class="muted">· Owner: ${b.owner}</span>` : ""}</li>`)}</ul>`
          : wr.blocking ? html`<span>${firstLine(wr.blocking)} <span class="muted small">(older note)</span></span>`
          : html`<span class="muted">None</span>`}</li>
      <li><span class="label">Next step</span>
        <span>${wr.next_step ? firstLine(wr.next_step) : html`<span class="muted">Not set</span>`}${wr.team_owner ? html` <span class="muted">· ${wr.team_owner}</span>` : ""}</span></li>
      <li><span class="label">Drafts</span>
        <span>${c.draft || 0} drafting · ${c.ready || 0} ready · ${c.in_mailbox || 0} in your mailbox${c.approved ? ` · ${c.approved} approved` : ""}${c.small_reply ? ` · ${c.small_reply} small repl${c.small_reply === 1 ? "y" : "ies"} waiting` : ""}${c.sent ? ` · ${c.sent} sent` : ""}${c.send_failed ? ` · ${c.send_failed} failed to send` : ""}${c.skipped ? ` · ${c.skipped} skipped` : ""}</span></li>
    </ol>`;
}

function draftsList(items) {
  const live = items.filter((x) => x.state !== "skipped");
  return html`
    <div class="section-head"><h2 id="cd-h">Drafts for this contract</h2><span class="label">${live.length}</span></div>
    ${live.length ? html`<div class="stack">${live.map((x) => html`<div class="needs-item">
        <div class="row" style="gap:6px;flex-wrap:wrap"><span class="badge ${x.state === "ready" ? "okb" : ""}">${DRAFT_STATE[x.state] || x.state}</span>
          ${x.not_before ? html`<span class="small muted">held until ${fmtFull(x.not_before)} ET</span>` : ""}</div>
        <strong>${x.subject || "(no subject yet)"}</strong>
        <div class="small"><span class="muted">To:</span> ${(x.to_addrs || []).join(", ") || "not set"}${(x.cc_addrs || []).length ? html` · <span class="muted">Cc:</span> ${x.cc_addrs.join(", ")}` : ""}</div>
        <div class="label">${x.created_by} wrote it · ${fmtWhen(x.created_at)}${x.mailbox_error ? html` · <span class="warn">couldn't go in: ${x.mailbox_error}</span>` : ""}</div>
        ${x.needs_work ? html`<div class="small warn">Needs work: ${x.needs_work}</div>` : ""}
        ${(x.lane_reasons || []).length ? html`<div class="small warn">Needs your OK: ${x.lane_reasons.map((r) => r.reason).join("; ")}</div>` : ""}
      </div>`)}</div>` : html`<p class="small muted" style="margin:0">No drafts yet.</p>`}
    <p class="small muted" style="margin:10px 0 0">Bots write drafts here and mark one ready when it's complete. Every day at 4 AM
      Eastern the ready ones go into the drafts folder of julio@pardodigital.com, never your personal Gmail. An email goes out
      from the scanner only while sending is switched on, after you approve it under Approvals (or tell Geoffrey to), or when it's
      a small reply your rules let a bot send. Those are listed on the Brief.</p>`;
}

async function contractSummary(el, noticeId, value) {
  const box = el.querySelector("#contract-summary"), dbox = el.querySelector("#contract-drafts");
  const id = encodeURIComponent(noticeId);
  const [wr, dr] = await Promise.all([
    get(`/opportunities/${id}/work-record`).catch(() => null),
    get(`/opportunities/${id}/drafts`).catch(() => null),
  ]);
  if (box) {
    if (wr) { mount(box, summaryBox(wr, value)); box.classList.toggle("is-blocked", (wr.open_blockers || []).length > 0); }
    else mount(box, html`<div class="section-head"><h2 id="cs-h">Summary</h2></div><p class="small muted" style="margin:0">Couldn't load the summary.</p>`);
  }
  if (dbox) mount(dbox, dr ? draftsList(dr.items || []) : html`<p class="small muted" style="margin:0">Couldn't load drafts.</p>`);
  const req = el.querySelector("#requirements-box");
  if (req && wr && wr.requirements) mount(req, html`<section class="card"><div class="section-head"><h2>Requirements</h2>
    <span class="label">BidSculper's list</span></div><div class="desc" style="max-height:none;white-space:pre-wrap">${wr.requirements}</div></section>`);
}

export async function render(el, { arg, ctx, isCurrent }) {
  mount(el, skeleton(3));
  let d;
  try { d = await get(`/opportunities/${encodeURIComponent(arg)}`); }
  catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
  if (!isCurrent()) return;
  const o = d.opportunity, s = d.score || { score: 0, bucket: "not_useful", reasons: [] };
  // The status that counts now (an undone row or a bot's no-bid on hold doesn't).
  const cur = d.status_now;
  const latest = cur ? { label: cur.status, author: cur.by, created_at: cur.at } : null;
  const byBot = {};
  for (const a of d.annotations) (byBot[a.author] = byBot[a.author] || []).push(a);
  const stateTxt = s.resolved_state || o.pop_state;
  // Outreach & Quotes goes on top once anything is logged; until then it sits lower down.
  const hasOutreach = !!(d.outreach && ((d.outreach.contacts || []).length || d.outreach.gate));
  const placeTxt = [o.pop_city, stateTxt].filter(Boolean).join(", ") || (s.location_basis === "remote" ? "Remote / nationwide" : "Not stated");
  const sourceTxt = o.source === "gpr" ? "Georgia GPR / SLED"
    : o.source === "api" ? "SAM.gov API"
    : o.source === "manual" ? "Added by hand"
    : o.source === "pardo" ? "Imported lead"
    : "SAM.gov daily file";
  const openTxt = o.source === "gpr" ? "Open on Georgia GPR" : "Open on SAM.gov";
  // Someone corrected the link, so it may not go to the source's own page any more.
  const linkEdit = o.link_source === "manual" ? { by: o.link_manual_by, note: o.link_manual_note }
    : o.link_source === "override" ? { by: o.link_override_by, note: o.link_override_note } : null;

  mount(el, html`
    <a href="#/opportunities" class="small" data-back>${icon("back")} Back</a>
    <div class="detail-head" style="margin-top:12px">
      <div class="back-col">${scoreRing(s.score, { size: "lg", bucket: s.bucket })}</div>
      <div>
        <div class="label primary">${o.type || "Notice"} · v${o.version}</div>
        <h1 style="margin-top:6px">${o.title}</h1>
        <div class="muted" style="margin-top:6px">${agency(o)}</div>
        <div class="row" style="margin-top:12px">
          ${fastWinBadge(o)} ${sourceBadge(o)} ${o.source === "gpr" ? "" : originBadge(o)} ${setAsideBadge(o.set_aside_code)} <span class="badge track">${trackName(s.track)}</span>
          ${laneBadge(s.lane)} ${captureBadge(s.pursuit)}
          ${bucketBadge(s.bucket)} ${due(o.response_deadline, { long: true, of: o })}
        </div>
        ${o.erate_bom?.summary ? html`<p class="small"><strong>E-Rate equipment</strong> ${o.erate_bom.summary}</p>` : ""}
        ${(s.flags || []).length ? html`<div class="row" style="margin-top:8px">${flagBadges(s.flags)}</div>` : ""}
        ${o.sam_cancelled_at ? html`<div class="row" style="margin-top:8px">${samCancelledBadge(o)}</div>` : ""}
        ${d.linecard && ((d.linecard.vendors || []).length || (d.linecard.gaps || []).length || (d.linecard.credit_fit && d.linecard.credit_fit.status !== "unknown")) ? html`<div class="row" style="margin-top:8px">${linecardBadges(d.linecard)}</div>` : ""}
        ${d.nmr_exempt_sweet_spot || (d.traps || []).length ? html`<div class="row" style="margin-top:8px">${nmrBadge(d)} ${trapBadges(d.traps)}</div>` : ""}
        ${(d.traps || []).length ? html`<div class="stack small" style="margin-top:6px">${d.traps.map((t) => html`<div><span class="badge warnb">${t.label}</span> <span class="muted">${t.evidence}</span></div>`)}</div>` : ""}
      </div>
      <div class="stack" style="align-items:flex-end">

        <a class="btn primary" href="${o.link}" target="_blank" rel="noopener noreferrer">${linkEdit ? "Open the bid page" : openTxt} ${icon("ext")}</a>
        ${linkEdit ? html`<div class="small muted">Link set by ${linkEdit.by}${linkEdit.note ? `: ${linkEdit.note}` : ""}</div>` : ""}
      </div>
    </div>

    ${o.sam_cancelled_at ? html`<div class="sam-cancel-banner section" role="alert">
      <strong>Cancelled on SAM.gov</strong>
      <span>SAM.gov cancelled this solicitation (first seen ${fmtWhen(o.sam_cancelled_at)}). The lead and its history are kept here; nothing was deleted.
      ${latest && latest.label === "cancelled" ? "It is marked Cancelled." : "Press Cancelled under Your decision to close it. It is not counted as a no-bid."}</span>
    </div>` : ""}

    <div class="grid-2 section detail-grid">
      <div class="stack" style="gap:24px">
        <section class="card contract-summary" id="contract-summary" aria-labelledby="cs-h">
          <div class="section-head"><h2 id="cs-h">Summary</h2></div>
          <p class="small muted" style="margin:0">Loading the summary…</p>
        </section>

        <section class="card" id="contract-drafts" aria-labelledby="cd-h">
          <div class="section-head"><h2 id="cd-h">Drafts for this contract</h2></div>
          <p class="small muted" style="margin:0">Loading drafts…</p>
        </section>

        <div class="label" style="margin:4px 0 -12px">Details · open one when you need it</div>

        ${fold("Line items and requirements", html`${summaryCard(d.summary, o.notice_id, priceAnchor(d.award_intel, d.comps))}
          <div id="requirements-box"></div>`)}

        ${fold("Documents and document gate", html`
        ${documentsCard(d.documents || [], d.document_check, o.source)}

        ${gateCard(d.gate)}`)}

        ${fold("Deadlines and SAM.gov changes", html`${deadlinesCard(d.deadlines, o.notice_id)}
        ${o.source === "gpr" ? "" : watchCard(d.watch, o.notice_id)}`)}

        ${fold("Line card, credit fit and distributor quotes", html`${linecardCard(d.linecard, o.notice_id)}
        <section class="card" id="dist-quotes"><div class="section-head"><h2>Distributor quotes</h2></div>
          <p class="small muted" style="margin:0">Loading credit lines…</p></section>`)}

        ${fold("Contract value and who won before", html`${valueCard(d.value)}
        ${awardsCard(d.awards, o.notice_id, d.award_intel, d.comps)}`)}

        ${fold("Why it scored", html`
        <section class="card"><div class="section-head"><h2>Why it scored ${Math.round(s.score)}</h2><span class="label">${s.reasons.length} rules applied</span></div>${breakdown(s)}</section>
`)}

        ${fold("Outreach, staged actions and bot notes", html`${(d.staged_actions || []).length ? stagedCard(d.staged_actions) : ""}
        ${outreachCard(d.outreach, d.outreach_summary, o.notice_id)}
        <section class="card"><div class="section-head"><h2>Bot notes</h2><span class="row" style="gap:8px">${d.fit_stale ? fitStaleBadge(d.fit_stale_why) : ""}<span class="label">${d.annotations.length} total</span></span></div>
          ${d.fit_stale ? html`<p class="small warn" style="margin:0 0 10px">SAM.gov posted a new amendment after the latest fit note. Ask the bot to assess it again.</p>` : ""}
          ${d.annotations.length ? Object.entries(byBot).map(([bot, list]) => html`
            <div class="label primary" style="margin:6px 0 8px">${bot}</div>
            <div class="stack">${list.slice().reverse().map((a) => html`<div class="fit${a.stale ? " is-stale" : ""}">
              <div class="label">${noteLabel(a, { when: true })} ${staleNoteBadge(a)}</div>
              ${a.stale && a.stale_why ? html`<div class="small muted">${a.stale_why}</div>` : ""}
              <div class="desc" style="max-height:none">${noteBody(a)}</div></div>`)}</div>`)
            : empty("No bot notes yet.", "bidsculper posts fit assessments here after a webhook alert; bid-writer, board-keeper and partner-finder add theirs as they work the bid.")}
        </section>
`, { open: (d.staged_actions || []).length > 0 || hasOutreach })}

        ${fold("Description, version and score history, alerts", html`
        <section class="card"><div class="section-head"><h2>Description</h2>
          ${o.description && o.description.length > 1200 ? html`<button class="btn ghost sm" data-expand>Show all</button>` : ""}</div>
          ${o.description ? html`<div class="desc" id="desc">${o.description}</div>` : empty("No description text.", "SAM.gov didn't include text for this notice. See Documents for its attachments.")}
        </section>
        <section class="card"><div class="section-head"><h2>Version history</h2><span class="label">now v${o.version}</span></div>
          <ol class="timeline">${d.versions.map((v) => html`<li><span class="node ${v.changes.length ? "amber" : "muted"}"></span>
            <div class="when">v${v.version}${v.seen_at ? ` · ${fmtWhen(v.seen_at)}` : ""}</div>
            <div class="what">${v.summary}</div>
            ${v.changes.length ? html`<ul class="reasons" style="margin-top:4px">${v.changes.map(changeLine)}</ul>` : ""}</li>`)}</ol>
        </section>
        <section class="card"><div class="section-head"><h2>Score history</h2></div>
          ${d.score_history.length ? html`${spark(d.score_history)}
            <ul class="reasons">${[...d.score_history].reverse().map((h) => html`<li><span class="pts">${Math.round(h.score)}</span>
              <span>${fmtWhen(h.scored_at)} · ${h.prev_bucket ? html`${h.prev_bucket.replace("_", " ")} → ` : ""}${h.bucket.replace("_", " ")} · v${h.notice_version}${h.rejected_by ? ` · ${REJECT[h.rejected_by] || h.rejected_by}` : ""}</span></li>`)}</ul>`
            : empty("No score changes recorded yet.", `Scored ${Math.round(s.score)} on ${fmtWhen(s.scored_at)}. Changes are kept from now on.`)}
        </section>
        <section class="card"><div class="section-head"><h2>Alerts sent</h2></div>
          ${d.alerts.length ? html`<ul class="reasons">${d.alerts.map((a) => html`<li>
            <span class="badge ${a.status === "failed" ? "fail" : "okb"}">${a.status}</span>
            <span>${CHANNEL[a.channel] || a.channel} · v${a.notice_version} · ${fmtWhen(a.at)}${a.detail ? ` · ${a.detail}` : ""}</span></li>`)}</ul>`
            : empty("No alerts for this notice.", s.score >= 55 ? "It qualifies; alerts go out at the next scan." : "Instant alerts go out at 55+; maybes go in the morning digest.")}
        </section>
`)}
      </div>

      <aside class="stack aside-first" style="gap:24px">
        <section class="card decision" aria-labelledby="dec-h">
          <h2 id="dec-h">Your decision</h2>
          <p class="small muted" style="margin:6px 0 12px">${latest ? html`Currently ${labelBadge(latest.label)} by ${latest.author}, ${fmtWhen(latest.created_at)}` : "No decision yet."}</p>
          <div class="opts" role="group" aria-label="Label">
            ${Object.entries(LABELS).map(([k, t]) => html`<button type="button" class="btn sm ${k === "not_interested" || k === "no_bid" || k === "lost" || k === "not_useful" ? "ghost" : ""}" data-label="${k}" aria-pressed="false">${t}</button>`)}
          </div>
          <div class="field" style="margin-top:12px"><label class="label" for="note">Note (optional)</label>
            <textarea class="input" id="note" maxlength="4000" placeholder="Why? e.g. site visit required, teaming partner needed"></textarea></div>
          <button class="btn primary" id="save" style="width:100%;margin-top:12px" disabled>Save decision</button>
        </section>

        <section class="card" id="submitted-card" aria-labelledby="sub-h" hidden></section>
        <section class="card" id="debrief-card" aria-labelledby="deb-h" hidden></section>

        ${jevCard(d.jev)}

        <section class="card"><h2 style="margin-bottom:14px">Key facts</h2>
          <dl class="facts">
            <div><dt>Deadline</dt><dd>${o.response_deadline ? html`${fmtFull(o.response_deadline)} ET<br>${due(o.response_deadline, { of: o })}` : "Not listed"}</dd></div>
            <div><dt>Posted</dt><dd>${fmtFull(o.posted_at)}</dd></div>
            <div><dt>Place of performance</dt><dd>${placeTxt}<br><span class="small muted">${BASIS[s.location_basis] || s.location_basis || ""}${s.location_confidence ? ` · ${s.location_confidence.toLowerCase()} confidence${s.location_note ? `: ${s.location_note}` : ""}` : ""}</span></dd></div>
            <div><dt>Set-aside</dt><dd>${o.set_aside || o.set_aside_code || "—"}</dd></div>
            <div><dt>NAICS / PSC</dt><dd class="tabular">${o.naics || "—"} / ${o.psc || "—"}</dd></div>
            <div><dt>Solicitation #</dt><dd class="tabular">${o.solicitation_number || "—"}</dd></div>
            <div><dt>Contact</dt><dd>${o.contact_name || "—"}${o.contact_email ? html`<br><a href="mailto:${o.contact_email}">${o.contact_email}</a>` : ""}${o.contact_phone ? html`<br><a href="tel:${o.contact_phone}">${o.contact_phone}</a>` : ""}</dd></div>
            <div><dt>Tracked since</dt><dd>${fmtWhen(o.first_seen_at)} · ${sourceTxt}</dd></div>
          </dl>
        </section>

        <section class="card"><h2 style="margin-bottom:12px">Decision history</h2>
          ${d.feedback.length ? html`<ol class="timeline">${d.feedback.slice().reverse().map((f) => html`<li><span class="node amber"></span>
            <div class="when">${fmtWhen(f.created_at)} · ${f.author}</div><div class="what">${labelBadge(f.label)}${f.undone_at ? html` <span class="small muted">${f.undone_by === "amendment" ? "stale: notice changed" : "undone"}</span>` : f.held ? html` <span class="small muted">on hold</span>` : ""}</div>
            ${f.note ? html`<div class="detail">${f.note}</div>` : ""}</li>`)}</ol>`
            : html`<p class="small muted" style="margin:0">Nobody has labeled this yet.</p>`}
        </section>
      </aside>
    </div>`);

  // back goes to wherever we came from (keeps list filters)
  el.querySelector("[data-back]").addEventListener("click", (e) => {
    if (history.length > 1) { e.preventDefault(); history.back(); }
  });
  const exp = el.querySelector("[data-expand]");
  if (exp) exp.addEventListener("click", () => { el.querySelector("#desc").classList.toggle("open"); exp.textContent = exp.textContent === "Show all" ? "Show less" : "Show all"; });

  wireOutreach(el, o.notice_id, (d.outreach && d.outreach.contacts) || [], () => { if (isCurrent()) render(el, { arg, ctx, isCurrent }); });
  const staged = el.querySelector(".staged-card");
  if (staged) bindActionButtons(staged, async () => { if (isCurrent()) await render(el, { arg, ctx, isCurrent }); });

  const sb = el.querySelector("[data-summarize]");
  if (sb) sb.addEventListener("click", async () => {
    sb.disabled = true; sb.textContent = "Reading the notice… (about 20–60 seconds)";
    try {
      await post(`/opportunities/${encodeURIComponent(o.notice_id)}/summary`);
      if (isCurrent()) render(el, { arg, ctx, isCurrent });
    } catch (err) {
      toast(err.message, { error: true });
      sb.disabled = false; sb.textContent = "Try again";
    }
  });

  const dlf = el.querySelector("[data-dl-form]");
  const dlBase = `/opportunities/${encodeURIComponent(o.notice_id)}/deadlines`;
  const dlDone = () => { toast("Saved"); if (isCurrent()) render(el, { arg, ctx, isCurrent }); };
  if (dlf) {
    dlf.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const f = new FormData(dlf);
      try {
        await post(dlBase, { kind: f.get("kind"), at: new Date(f.get("at")).toISOString(), label: f.get("label") || null });
        dlDone();
      } catch (err) { toast(err.message, { error: true }); }
    });
  }
  el.querySelectorAll("[data-dl-clear]").forEach((b) => b.addEventListener("click", async () => {
    try {
      await api(`${dlBase}/${b.dataset.dlClear}?slot=${encodeURIComponent(b.dataset.dlSlot)}`, { method: "DELETE" });
      dlDone();
    } catch (err) { toast(err.message, { error: true }); }
  }));

  const wc = el.querySelector("[data-watch-check]");
  if (wc) wc.addEventListener("click", async () => {
    wc.disabled = true; wc.textContent = "Checking SAM.gov…";
    try {
      const r = await post(`/opportunities/${encodeURIComponent(o.notice_id)}/watch/check`, {});
      const st = r.item && r.item.status;
      toast(st === "CANCELLED" ? "SAM.gov shows this notice as cancelled." : st === "GONE"
        ? "SAM.gov still answers \"not found\" for this notice." : st === "UNKNOWN"
        ? "Could not reach SAM.gov. Try again later." : st === "CHANGED" ? "SAM.gov changed this notice. See the list below."
        : "No change on SAM.gov.");
      if (isCurrent()) render(el, { arg, ctx, isCurrent });
    } catch (err) { toast(err.message, { error: true }); wc.disabled = false; wc.textContent = "Check SAM.gov now"; }
  });

  const mf = el.querySelector("[data-manual]");
  if (mf) {
    const save = async (body) => {
      try {
        await put(`/opportunities/${encodeURIComponent(o.notice_id)}/manual`, body);
        toast("Saved");
        if (isCurrent()) render(el, { arg, ctx, isCurrent });
      } catch (err) { toast(err.message, { error: true }); }
    };
    mf.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const f = new FormData(mf);
      const body = { clear: [] };
      const dl = f.get("deadline"), am = f.get("amendment");
      if (dl) body.response_deadline = new Date(dl).toISOString(); else body.clear.push("response_deadline");
      if (am !== "") body.amendment_number = Number(am); else body.clear.push("amendment_number");
      save(body);
    });
    mf.querySelector("[data-manual-clear]").addEventListener("click", () => save({ clear: ["response_deadline", "amendment_number"] }));
  }

  distributorQuotesCard(el.querySelector("#dist-quotes"), o.notice_id);
  contractSummary(el, o.notice_id, d.value);

  const lcb = el.querySelector("[data-linecard]");
  if (lcb) lcb.addEventListener("click", async () => {
    lcb.disabled = true; lcb.textContent = "Checking…";
    try {
      await post(`/opportunities/${encodeURIComponent(o.notice_id)}/linecard/refresh`);
      if (isCurrent()) render(el, { arg, ctx, isCurrent });
    } catch (err) {
      toast(err.message, { error: true });
      lcb.disabled = false; lcb.textContent = "Try again";
    }
  });

  const ab = el.querySelector("[data-awards]");
  if (ab) ab.addEventListener("click", async () => {
    ab.disabled = true; ab.textContent = "Looking up past awards… (a few seconds)";
    try {
      await post(`/opportunities/${encodeURIComponent(o.notice_id)}/awards`);
      if (isCurrent()) render(el, { arg, ctx, isCurrent });
    } catch (err) {
      toast(err.message, { error: true });
      ab.disabled = false; ab.textContent = "Try again";
    }
  });

  const dt = el.querySelector("[data-doctext]");
  if (dt) dt.addEventListener("click", async () => {
    const box = el.querySelector("#doctext");
    if (!box.hidden) { box.hidden = true; dt.textContent = "Show document text"; return; }
    dt.disabled = true;
    try {
      if (!box.dataset.loaded) {
        const r = await get(`/opportunities/${encodeURIComponent(o.notice_id)}/documents?max_chars=150000&fenced=false`);
        box.textContent = r.documents.filter((x) => x.status === "ok")
          .map((x) => `=== ${x.name} ===\n\n${x.text}${x.text_truncated ? "\n[…cut]" : ""}`).join("\n\n");
        box.dataset.loaded = "1";
      }
      box.hidden = false; dt.textContent = "Hide document text";
    } catch (err) { toast(err.message, { error: true }); }
    dt.disabled = false;
  });

  submittedCard(el.querySelector("#submitted-card"), o.notice_id, () => render(el, { arg, ctx, isCurrent }));
  debriefCard(el.querySelector("#debrief-card"), o.notice_id, () => render(el, { arg, ctx, isCurrent }));

  let chosen = null;
  const save = el.querySelector("#save");
  el.querySelector(".opts").addEventListener("click", (e) => {
    const b = e.target.closest("[data-label]"); if (!b) return;
    chosen = b.dataset.label;
    el.querySelectorAll("[data-label]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    save.disabled = false;
    save.textContent = `Save: ${LABELS[chosen]}`;
  });
  save.addEventListener("click", async () => {
    save.disabled = true;
    try {
      await post(`/opportunities/${encodeURIComponent(o.notice_id)}/feedback`, { label: chosen, note: el.querySelector("#note").value.trim() || null });
      toast(`Saved: ${LABELS[chosen]}.`);
      render(el, { arg, ctx, isCurrent });
    } catch (err) { toast(err.message, { error: true }); save.disabled = false; }
  });
}

/** Bid tracking part 1: Mark submitted. Julio only (the API answers bots with
 *  403, and then the card stays hidden). The price never leaves this card. */
/** Today as YYYY-MM-DD on Julio's (Eastern) calendar, not UTC's. */
const todayET = () => new Intl.DateTimeFormat("en-CA", { timeZone: TZ }).format(new Date());

async function submittedCard(box, noticeId, rerender) {
  if (!box) return;
  let rec;
  try { rec = (await get(`/opportunities/${encodeURIComponent(noticeId)}/submitted`)).submitted; }
  catch { return; }
  const today = todayET();
  const money = (v) => (v == null ? "—" : "$" + Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 }));
  box.hidden = false;
  mount(box, html`
    <h2 id="sub-h">Submitted bid</h2>
    ${rec ? html`<p class="small muted" style="margin:6px 0 12px">Sent ${rec.submitted_on} · your total ${money(rec.total_price)}
      ${rec.contracting_officer ? ` · to ${rec.contracting_officer}` : ""}${rec.proposal_file ? ` · ${rec.proposal_file}` : ""}</p>`
      : html`<p class="small muted" style="margin:6px 0 12px">Mark it once you send the bid. Your price stays with you; the bots only see the date.</p>`}
    <div class="field"><label class="label" for="sub-on">Date sent</label>
      <input class="input" type="date" id="sub-on" max="${today}" value="${rec ? rec.submitted_on : today}"></div>
    <div class="field"><label class="label" for="sub-price">Your total price ($)</label>
      <input class="input" type="number" id="sub-price" min="0" step="0.01" value="${rec && rec.total_price != null ? rec.total_price : ""}"></div>
    <div class="field"><label class="label" for="sub-file">Proposal file name</label>
      <input class="input" id="sub-file" maxlength="255" value="${rec && rec.proposal_file ? rec.proposal_file : ""}"></div>
    <div class="field"><label class="label" for="sub-co">Contracting officer</label>
      <input class="input" id="sub-co" maxlength="255" value="${rec && rec.contracting_officer ? rec.contracting_officer : ""}"></div>
    <button class="btn ${rec ? "" : "primary"}" id="sub-save" style="width:100%;margin-top:12px">${rec ? "Update" : "Mark submitted"}</button>
    <div id="award-watch"></div>`);
  if (rec) awardWatch(box.querySelector("#award-watch"), noticeId, rerender);
  const btn = box.querySelector("#sub-save");
  btn.addEventListener("click", async () => {
    const val = (id) => box.querySelector(id).value.trim();
    const price = val("#sub-price");
    btn.disabled = true;
    try {
      await put(`/opportunities/${encodeURIComponent(noticeId)}/submitted`, {
        submitted_on: val("#sub-on"), total_price: price === "" ? null : Number(price),
        proposal_file: val("#sub-file") || null, contracting_officer: val("#sub-co") || null,
      });
      toast(rec ? "Submitted bid updated." : "Marked submitted.");
      rerender();
    } catch (err) { toast(err.message, { error: true }); btn.disabled = false; }
  });
}

/** Bid tracking part 5: the debrief reminder. Julio enters the day the award or
 *  exclusion notice reached him; the card shows the deadline and a drafted
 *  request to copy and send himself. Owner only, like Mark submitted. */
async function debriefCard(box, noticeId, rerender) {
  if (!box) return;
  let rec;
  try { rec = (await get(`/opportunities/${encodeURIComponent(noticeId)}/debrief`)).debrief; }
  catch { return; }
  const today = todayET();
  const url = `/opportunities/${encodeURIComponent(noticeId)}/debrief`;
  box.hidden = false;
  mount(box, html`
    <h2 id="deb-h">Debrief</h2>
    ${rec ? (rec.requested_on
      ? html`<p class="small muted" style="margin:6px 0 12px">Request sent ${rec.requested_on}.</p>`
      : html`<p class="small" style="margin:6px 0 12px"><b>Request due ${rec.due_on}</b>. It's on your Deadlines calendar and the usual alerts fire.</p>`)
      : html`<p class="small muted" style="margin:6px 0 12px">Lost one? Enter the day the award notice reached you. The request is usually due 3 days later.</p>`}
    <div class="field"><label class="label" for="deb-on">Day the notice reached you</label>
      <input class="input" type="date" id="deb-on" max="${today}" value="${rec ? rec.received_on : today}"></div>
    <div class="field"><label class="label" for="deb-kind">Notice</label>
      <select class="input" id="deb-kind">
        <option value="award" ${!rec || rec.kind === "award" ? "selected" : ""}>Award to someone else</option>
        <option value="exclusion" ${rec && rec.kind === "exclusion" ? "selected" : ""}>My offer was excluded</option>
      </select></div>
    <div class="field"><label class="label" for="deb-stated">Deadline the notice states (if any)</label>
      <input class="input" type="date" id="deb-stated" value="${rec && rec.stated_deadline ? rec.stated_deadline : ""}"></div>
    <button class="btn ${rec ? "" : "primary"}" id="deb-save" style="width:100%;margin-top:12px">${rec ? "Update" : "Set debrief deadline"}</button>
    ${rec ? html`
      <div class="field" style="margin-top:14px"><label class="label" for="deb-draft">Draft request${rec.draft.to ? ` to ${rec.draft.to}` : ""}</label>
        <textarea class="input" id="deb-draft" rows="12" readonly>Subject: ${rec.draft.subject}

${rec.draft.body}</textarea></div>
      <div style="display:flex;gap:8px;margin-top:8px">
        <button class="btn" id="deb-copy" style="flex:1">Copy draft</button>
        ${rec.requested_on ? "" : html`<button class="btn primary" id="deb-sent" style="flex:1">I sent it</button>`}
        <button class="btn" id="deb-del">Remove</button>
      </div>` : ""}`);
  const act = async (btn, fn, msg) => {
    btn.disabled = true;
    try { await fn(); toast(msg); rerender(); }
    catch (err) { toast(err.message, { error: true }); btn.disabled = false; }
  };
  const save = box.querySelector("#deb-save");
  save.addEventListener("click", () => act(save, () => put(url, {
    received_on: box.querySelector("#deb-on").value, kind: box.querySelector("#deb-kind").value,
    stated_deadline: box.querySelector("#deb-stated").value || null,
  }), "Debrief deadline set."));
  const copy = box.querySelector("#deb-copy");
  if (copy) copy.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(box.querySelector("#deb-draft").value); toast("Draft copied."); }
    catch { box.querySelector("#deb-draft").select(); toast("Select all and copy.", { error: true }); }
  });
  const sent = box.querySelector("#deb-sent");
  if (sent) sent.addEventListener("click", () => act(sent, () => post(`${url}/sent`, {}), "Marked sent. The alerts stop."));
  const rm = box.querySelector("#deb-del");
  if (rm) rm.addEventListener("click", () => act(rm, () => api(url, { method: "DELETE" }), "Debrief reminder removed."));
}

/** Bid tracking part 2: Award watch, under the submitted bid. Shows who SAM or
 *  USAspending says won and suggests Won or Lost; his tap is the usual status. */
async function awardWatch(box, noticeId, rerender) {
  let w;
  const base = `/opportunities/${encodeURIComponent(noticeId)}`;
  try { w = (await get(`${base}/award-watch`)).award_watch; } catch { return; }
  const money = (v) => (v == null ? null : "$" + Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 }));
  const SUG = { won: "Won", lost: "Lost" };
  let body;
  if (!w || w.state === "watching") {
    body = html`<p class="small muted" style="margin:0 0 8px">No award posted yet. Checked daily on SAM, then USAspending${w && w.checked_at ? html` (last ${fmtWhen(w.checked_at)})` : ""}.</p>
      <button class="btn" id="aw-check" style="width:100%">Check now</button>`;
  } else if (w.state === "found") {
    const facts = [w.award_date && `awarded ${w.award_date}`, money(w.amount), w.offers != null && `${w.offers} offers received`]
      .filter(Boolean).join(" · ");
    body = html`<p class="small" style="margin:0 0 4px"><b>${w.winner || "Winner not named yet"}</b>${w.winner_uei ? html` <span class="muted">UEI ${w.winner_uei}</span>` : ""}</p>
      ${facts ? html`<p class="small muted" style="margin:0 0 4px">${facts}</p>` : ""}
      <p class="small muted" style="margin:0 0 8px">${w.why || ""}${w.award_url ? html` <a href="${w.award_url}" target="_blank" rel="noopener">USAspending</a>` : ""}</p>
      <div style="display:flex;gap:8px">
        ${w.suggestion ? html`<button class="btn primary" id="aw-yes" data-label="${w.suggestion}" style="flex:1">Confirm ${SUG[w.suggestion]}</button>` : ""}
        <button class="btn" id="aw-no" style="flex:1">Not this bid</button>
      </div>`;
  } else if (w.state === "confirmed") {
    body = html`<p class="small muted" style="margin:0">Done: ${SUG[w.suggestion] || "settled"}${w.winner ? html` · winner ${w.winner}` : ""}.</p>`;
  } else {
    body = html`<p class="small muted" style="margin:0">Not watching this bid.</p>`;
  }
  mount(box, html`<h3 class="label" style="margin:16px 0 6px">Award watch</h3>${body}`);
  const act = (id, fn, msg) => {
    const b = box.querySelector(id); if (!b) return;
    b.addEventListener("click", async () => {
      b.disabled = true;
      try { await fn(b); toast(msg); rerender(); }
      catch (err) { toast(err.message, { error: true }); b.disabled = false; }
    });
  };
  act("#aw-check", () => post(`${base}/award-watch/check`, {}), "Checked.");
  act("#aw-yes", (b) => post(`${base}/feedback`, { label: b.dataset.label, note: "Confirmed from Award watch" }), "Saved.");
  act("#aw-no", () => post(`${base}/award-watch/dismiss`, {}), "Got it. Still watching.");
}

const DIST_QUOTE_STATUSES = ["requested", "quoted", "committed", "ordered", "paid", "expired", "declined", "canceled"];
const DIST_QUOTE_LABEL = {
  requested: "Requested", quoted: "Quoted", committed: "Committed", ordered: "Ordered",
  paid: "Paid", expired: "Expired", declined: "Declined", canceled: "Canceled",
};

function exactUsd(v) {
  if (v == null || v === "") return "—";
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  const cents = Math.round(Math.abs(n) * 100) % 100 !== 0;
  return n.toLocaleString("en-US", {
    style: "currency", currency: "USD", minimumFractionDigits: cents ? 2 : 0, maximumFractionDigits: 2,
  });
}

function distHeadroomLine(line) {
  if (!line) return "";
  const word = line.over_limit ? "Over the credit line" : line.tight_headroom ? "Tight headroom" : "Room left";
  return html`<p class="small dist-head" data-dist-head><strong>${word}.</strong>
    ${exactUsd(line.remaining_headroom)} remaining on ${line.name} (${exactUsd(line.credit_limit)} ${line.terms}).
    Pending quotes would leave ${exactUsd(line.projected_headroom)}.</p>`;
}

/** Quotes logged on this notice, plus a form that shows the selected line's live Net-30 headroom. */
async function distributorQuotesCard(box, noticeId) {
  if (!box) return;
  let lines, quotes;
  try {
    [lines, quotes] = await Promise.all([
      get("/api/distributors"),
      get("/api/distributor-quotes", { notice_id: noticeId }),
    ]);
  } catch (err) {
    mount(box, html`<div class="section-head"><h2>Distributor quotes</h2></div>
      <p class="small warn" style="margin:0">${err.message || "Could not load distributor quotes."}</p>`);
    return;
  }
  const dists = lines.distributors || [];
  const items = quotes.quotes || [];
  const byId = Object.fromEntries(dists.map((d) => [String(d.id), d]));
  const selected = () => byId[box.querySelector("#dq-dist")?.value] || dists[0];
  const statusOpts = (current) => DIST_QUOTE_STATUSES.map((s) => html`<option value="${s}" ${s === current ? "selected" : ""}>${DIST_QUOTE_LABEL[s]}</option>`);
  mount(box, html`
    <div class="section-head"><h2>Distributor quotes</h2><span class="label">${items.length} on this notice</span></div>
    <div id="dq-head">${distHeadroomLine(dists[0])}</div>
    ${items.length ? html`<div class="oc-wrap"><table class="oc-table"><thead><tr>
        <th>Distributor</th><th>Status</th><th>Amount</th><th>Ref</th><th>Expires</th></tr></thead><tbody>
      ${items.map((q) => html`<tr class="oc-row">
        <td data-th="Distributor"><strong>${q.distributor_name || "Distributor"}</strong>
          ${q.notes ? html`<div class="small muted">${q.notes}</div>` : ""}</td>
        <td data-th="Status"><span class="badge qs-${q.status}">${DIST_QUOTE_LABEL[q.status] || q.status}</span></td>
        <td class="tabular" data-th="Amount">${exactUsd(q.quote_amount)}</td>
        <td data-th="Ref">${q.quote_ref || "—"}</td>
        <td class="small" data-th="Expires">${q.expires_at ? fmtWhen(q.expires_at) : "—"}</td>
      </tr>`)}
    </tbody></table></div>` : html`<p class="small muted" style="margin:0 0 12px">No quote request on this notice yet.</p>`}
    <form class="oc-form" id="dq-form" style="margin-top:12px">
      <label class="label">Distributor
        <select class="input" id="dq-dist" name="distributor_id">
          ${dists.map((d) => html`<option value="${d.id}">${d.name} · ${exactUsd(d.remaining_headroom)} left</option>`)}
        </select></label>
      <label class="label">Amount
        <input class="input" name="quote_amount" type="number" min="0" step="0.01" inputmode="decimal" placeholder="0.00"></label>
      <label class="label">Status
        <select class="input" name="status">${statusOpts("requested")}</select></label>
      <label class="label">Reference
        <input class="input" name="quote_ref" maxlength="128" placeholder="Their quote number"></label>
      <label class="label wide">Notes
        <input class="input" name="notes" maxlength="4000" placeholder="What you asked them for"></label>
      <div class="oc-actions"><button class="btn primary" type="submit">Log quote request</button></div>
    </form>`);
  const head = box.querySelector("#dq-head");
  const sel = box.querySelector("#dq-dist");
  if (sel && head) sel.addEventListener("change", () => { head.innerHTML = ""; mount(head, distHeadroomLine(selected())); });
  const form = box.querySelector("#dq-form");
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const f = new FormData(form);
    const btn = form.querySelector("button");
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
      });
      toast("Quote request logged. Headroom updated.");
      distributorQuotesCard(box, noticeId);
    } catch (err) {
      toast(err.message, { error: true });
      btn.disabled = false;
    }
  });
}
