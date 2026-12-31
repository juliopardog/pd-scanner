// Small UI toolkit: safe HTML templates, Eastern-time formatting, shared pieces.

// ------------------------------------------------------------- templating --
class Raw { constructor(s) { this.s = s; } toString() { return this.s; } }
export const raw = (s) => new Raw(String(s ?? ""));
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
export const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ESC[c]);
function render(v) {
  if (v === null || v === undefined || v === false) return "";
  if (v instanceof Raw) return v.s;
  if (Array.isArray(v)) return v.map(render).join("");
  return esc(String(v));
}
/** Tagged template: interpolations are escaped unless wrapped in raw()/html``. */
export function html(strings, ...vals) {
  let out = strings[0];
  vals.forEach((v, i) => { out += render(v) + strings[i + 1]; });
  return new Raw(out);
}
export function mount(el, tpl) { el.innerHTML = render(tpl); return el; }

// ----------------------------------------------------------------- time ---
export const TZ = "America/New_York";
const fmt = (opts) => new Intl.DateTimeFormat("en-US", { timeZone: TZ, ...opts });
const F = {
  time: fmt({ hour: "numeric", minute: "2-digit" }),
  dayTime: fmt({ weekday: "short", hour: "numeric", minute: "2-digit" }),
  date: fmt({ month: "short", day: "numeric" }),
  dateY: fmt({ month: "short", day: "numeric", year: "numeric" }),
  full: fmt({ weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }),
  ymd: fmt({ year: "numeric", month: "2-digit", day: "2-digit" }),
  weekdayLong: fmt({ weekday: "long", month: "long", day: "numeric" }),
  hour: fmt({ hour: "numeric", hourCycle: "h23" }),
};
export const toDate = (v) => (v instanceof Date ? v : v ? new Date(v) : null);
const sameDay = (a, b) => F.ymd.format(a) === F.ymd.format(b);
export function fmtTime(v) { const d = toDate(v); return d ? F.time.format(d) : "—"; }
export function fmtDate(v) {
  const d = toDate(v); if (!d) return "—";
  return d.getFullYear() === new Date().getFullYear() ? F.date.format(d) : F.dateY.format(d);
}
export function fmtFull(v) { const d = toDate(v); return d ? F.full.format(d) : "—"; }
/** "2:41 PM" today, "Tue 9:12 PM" this week, else "Nov 12, 2:41 PM". */
export function fmtWhen(v) {
  const d = toDate(v); if (!d) return "—";
  const now = new Date();
  if (sameDay(d, now)) return F.time.format(d);
  if (Math.abs(now - d) < 6 * 864e5) return F.dayTime.format(d);
  return `${fmtDate(d)}, ${F.time.format(d)}`;
}
export function ago(v) {
  const d = toDate(v); if (!d) return "never";
  const s = (Date.now() - d) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) { const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60); return m && h < 6 ? `${h} h ${m} min ago` : `${h} h ago`; }
  const days = Math.round(s / 86400); return `${days} day${days === 1 ? "" : "s"} ago`;
}
export function untilText(v) {
  const d = toDate(v); if (!d) return "—";
  const s = (d - Date.now()) / 1000;
  if (s <= 0) return "due now";
  return sameDay(d, new Date()) ? F.time.format(d) : fmtWhen(d);
}
export function greeting() {
  const h = Number(F.hour.format(new Date()));
  return h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
}
export const todayLong = () => F.weekdayLong.format(new Date());

/** Deadline countdown: red < 7 days, amber < 14. */
/** The note next to a due date whose wrong year on SAM.gov the scanner corrected. */
export const yearNote = (o) => (o && o.deadline_year_corrected ? html` <span class="small muted">year corrected from SAM</span>` : "");

/** `of`: the item the deadline came from, for the "year corrected" note. */
export function due(deadline, { long = false, of = null } = {}) {
  const d = toDate(deadline);
  if (!d) return html`<span class="due later">no deadline listed</span>`;
  const ms = d - Date.now();
  const days = ms / 864e5;
  let txt, cls;
  if (ms < 0) { txt = `closed ${fmtDate(d)}`; cls = "closed"; }
  else if (sameDay(d, new Date())) { txt = `due today ${F.time.format(d)}`; cls = "urgent"; }
  else if (days < 1.5 && sameDay(d, new Date(Date.now() + 864e5))) { txt = `due tomorrow ${F.time.format(d)}`; cls = "urgent"; }
  else {
    const n = Math.ceil(days);
    txt = `due in ${n} days`; cls = n < 7 ? "urgent" : n < 14 ? "soon" : "later";
    if (long) txt += ` · ${fmtDate(d)}`;
  }
  return html`<span class="due ${cls}" title="${fmtFull(d)} Eastern">${txt}</span>${yearNote(of)}`;
}

// ---------------------------------------------------------- vocabulary ---
export const TRACKS = {
  cloud_it: "Cloud & IT", flooring: "Commercial Flooring", resell_supply: "Supply & Resell", drone: "Drone / UAS",
};
export const trackName = (t) => TRACKS[t] || (t ? t.replace(/_/g, " ") : "—");
export const LABELS = {
  interested: "Interested", research: "Research", bid: "Bid", won: "Won", lost: "Lost", no_bid: "No-bid",
  not_interested: "Not interested", not_useful: "Not useful", cancelled: "Cancelled",
};
/** Julio's own rejections. Not useful sits with the older pass labels. */
export const REJECT_REASONS = [
  ["not_interested", "Not interested"],
  ["no_bid", "No-bid"],
  ["lost", "Lost"],
  ["not_useful", "Not useful"],
];
export const REJECT = {
  set_aside: "set-aside not targeted", inactive: "notice inactive/archived", notice_type: "notice type not targeted",
  cancelled: "cancelled", deadline_passed: "deadline passed", deadline_too_close: "deadline too close to bid",
  not_relevant: "not relevant to your tracks", geography: "outside your target states",
  duplicate: "older duplicate of the same solicitation", no_tracks: "no tracks configured",
  jev: "Jev: not Pardo's work", overseas: "work is outside the US",
  out_of_capability: "outside your capability (title)", not_flooring: "flooring is not the main work",
  awarded: "already awarded (type not updated in the SAM file)",
};
export const BASIS = {
  pop: "from the notice's place of performance",
  text: "named in the notice text (place of performance left blank)",
  zip: "from a ZIP code (place of performance or description)",
  office: "guessed from the contracting office's state, not confirmed",
  remote: "remote / nationwide work",
  unknown: "not stated in the notice",
};
export const CHANNEL = { email: "Email alert", digest: "Daily digest email", webhook: "Bot alert (webhook)" };

/** "🟡 LEAN BID" when the fit note's call is known, otherwise "". */
export function bidCallTag(emoji, label) {
  return emoji && label ? `${emoji} ${label}` : "";
}

/** Header for a bot note. A known bid call leads, so it shows before the score. */
export function noteLabel(n, { author = false, when = false } = {}) {
  const parts = [];
  if (author && n.author) parts.push(n.author);
  const tag = n.kind === "fit_assessment" ? bidCallTag(n.bid_emoji, n.bid_label) : "";
  parts.push(tag || String(n.kind || "note").replace(/_/g, " "));
  if (n.fit_score != null && n.fit_score !== "") parts.push(`fit ${Math.round(Number(n.fit_score))}`);
  let text = parts.join(" · ");
  if (when && n.created_at) text += ` · ${fmtWhen(n.created_at)}`;
  return text;
}

/** Note text with the bid-call emoji on the recommendation line, when we have one. */
export function noteBody(n) {
  return n.display_body != null ? n.display_body : (n.body || "");
}

export function setAsideBadge(code) {
  if (!code) return "";
  if (code.startsWith("SDVOSB")) return html`<span class="badge sdvosb" title="${code}">SDVOSB${code === "SDVOSBS" ? " sole source" : ""}</span>`;
  if (code === "VSA" || code === "VSS") return html`<span class="badge va" title="${code}">VA veteran${code === "VSS" ? " sole source" : ""}</span>`;
  if (code === "SBA") return html`<span class="badge" title="SBA">Small business</span>`;
  if (code === "SBP") return html`<span class="badge" title="SBP">Partial small biz</span>`;
  return html`<span class="badge">${code}</span>`;
}
export const labelBadge = (l) => (l ? html`<span class="badge label-${l}">${LABELS[l] || l}</span>` : "");
/** SAM.gov cancelled the solicitation (amendment watcher). Shown even before anyone sets the Cancelled status. */
export const samCancelledBadge = (o) => (o && o.sam_cancelled_at
  ? html`<span class="badge sam-cancelled" title="SAM.gov cancelled this solicitation on ${fmtWhen(o.sam_cancelled_at)}. The lead is kept here for your records.">Cancelled on SAM.gov</span>`
  : "");
/** The latest fit note was written before SAM.gov's latest amendment. */
export const fitStaleBadge = (why) => html`<span class="badge fit-stale" title="${why || "A new amendment was posted after this note. Ask the bot to assess it again."}">Fit note stale — amended</span>`;
/** One bot note (annotation) written before the latest amendment. */
export const staleNoteBadge = (n) => (n && n.stale
  ? html`<span class="badge fit-stale" title="${n.stale_why || ""}">Stale — new amendment posted</span>`
  : "");
// Intake widening (Gap 1): lane, capture lead ("not a bid yet") and review flags.
export const LANES = {
  A: "Flooring & finishes", "A*": "Construction NAICS, flooring dominant", "A+": "Construction notice, flooring title",
  B: "IT / software / cloud", C: "Supply / resell", D: "Drone / UAS",
};
export const FLAGS = {
  NO_SET_ASIDE: "No set-aside: competing with large businesses", CERTIFICATION: "Set-aside you are not certified for",
  LARGE_VEHICLE: "Large vehicle (GWAC/IDIQ/enterprise)", INCUMBENT_FOLLOW_ON: "Follow-on (II, III…): incumbent likely",
  SPECIAL_PROGRAM: "Special program (CSO/OTA/prototype), not a FAR quote", SIZE: "May be large",
  OUT_OF_CAPABILITY: "Title suggests work outside your capability", CLEARANCE: "Security clearance",
  DEADLINE: "Very short deadline", JEV_LOW_FIT: "Jev doubts the fit",
  VA_NCO7: "VA Network Contract Office 7 (Southeast GA/SC/AL): priority agency",
  HUBZONE_WATCH: "HUBZone watch (certification pending, not bid-ready)",
  LOW_PRIORITY_NAICS: "Low-priority NAICS (236220 general construction): down-ranked, not hidden",
  OEM_AUTHORIZATION: "Brand-name resale needing OEM/manufacturer authorization: down-ranked, not hidden",
  NON_FIT_TRADE: "Title names a trade Pardo does not do (roofing, janitorial, staffing...)",
  NEGATIVE_KEYWORD: "Title has a word from the non-fit trade list",
  SPIN_REQUIRED: "E-Rate / USAC work: bidding needs a USAC SPIN (service provider number). Score unchanged",
  SECOND_DISTRIBUTOR: "A named brand is not on the TD SYNNEX line card or an active distributor's brand list",
  CLEARANCE_DOCS: "An attachment mentions a clearance: check it before you bid",
  RESTRICTED_VEHICLE: "Mentions a contract vehicle Pardo does not hold: check who may bid",
  BIG_DEAL: "Over $150K: ranked lower, never hidden",
  FAST_DELIVERY: "Delivery under 10 days after the order: check distributor lead times",
  FINALIST_BLOCKER: "The AI summary found a hard blocker",
  FINALIST_REVIEW: "The AI summary found something to review before bidding",
  FINALIST_NOTE: "The AI summary found a sourcing rule (TAA or Section 889)",
  TAA: "Trade Agreements Act: country of origin matters",
  SECTION_889: "Section 889: no Huawei, ZTE, Hikvision, Dahua or Hytera equipment",
  BUY_AMERICAN: "Buy American applies",
  BRAND_NAME_OR_EQUAL: "Brand name or equal",
  NEW_ONLY: "New, factory-sealed products only",
};
export const laneBadge = (l) => (l ? html`<span class="badge lane" title="Lane ${l}: ${LANES[l] || ""}">Lane ${l}</span>` : "");
const ORIGIN_LABEL = { sam: "SAM.gov", fedconnect: "FedConnect", gpr: "Georgia GPR", dibbs: "DIBBS", other: "Other portal" };
export function lineCardBadges(tags) {
  return (Array.isArray(tags) ? tags : []).map((t) => {
    const brand = t && typeof t === "object" ? t.brand : t;
    const who = t && typeof t === "object" && t.distributor ? t.distributor : "TD SYNNEX";
    return brand ? html`<span class="badge track" title="On the ${who} line card">${who}: ${brand}</span>` : "";
  });
}
export function originBadge(o) {
  if (!o || !o.manual_ingest) return "";
  const label = o.ingest_portal || ORIGIN_LABEL[o.ingest_origin] || "";
  if (!label) return "";
  const by = o.ingested_by ? `Added by ${o.ingested_by}` : "Added by hand";
  return html`<span class="badge muted" title="${by}">${label}</span>`;
}
export const captureBadge = (p) => (p === "capture" ? html`<span class="badge side research" title="Market research: sources sought, RFI, presolicitation, special notice, or a white-paper call. No award comes from this notice.">Market research</span>` : "");
export const fastWinBadge = (o) => o.fast_win ? html`<span class="badge va" title="Check the estimate or purchase card terms">Fast win</span>` : "";
export const flagBadges = (flags) => (flags || []).map((f) => html`<span class="badge muted" title="${FLAGS[f] || f}">⚑ ${f.replace(/_/g, " ").toLowerCase()}</span> `);
export const bucketBadge = (b) => html`<span class="badge bucket-${b}">${b === "not_useful" ? "not useful" : b}</span>`;

export function creditFitBadge(fit, { showUnknown = false } = {}) {
  if (!fit || !fit.status) return "";
  if (fit.status === "unknown" && !showUnknown) return "";
  const cls = fit.status === "fits" ? "okb" : fit.status === "borderline" ? "warnb" : fit.status === "over" ? "lc-over" : "muted";
  const tip = [fit.summary, fit.basis ? `Basis: ${fit.basis}` : ""].filter(Boolean).join(" · ");
  return html`<span class="badge ${cls} lc-fit-chip" title="${tip}">${fit.label || "Credit Fit"}</span>`;
}

function vendorTier(v) {
  if (v && (v.tier === "direct" || v.tier === "shared")) return v.tier;
  if (v && v.channel === "td_synnex") return "direct";
  if (v && (v.channel === "shared" || v.channel === "dlt")) return "shared";
  return "";
}

function tierChip(list, cls, label) {
  if (!list.length) return "";
  const names = list.slice(0, 3).map((v) => v.display || v.name);
  const more = list.length > 3 ? ` +${list.length - 3}` : "";
  const tip = label + ": " + list.map((v) => `${v.display || v.name} (${v.channel_label || v.channel})`).join(", ");
  return html`<span class="badge ${cls}" title="${tip}">${label}: ${names.join(", ")}${more}</span>`;
}

export function linecardBadges(lc, { showUnknown = false } = {}) {
  if (!lc) return "";
  const out = [];
  const vendors = lc.vendors || [];
  const direct = lc.matched_direct || vendors.filter((v) => vendorTier(v) === "direct");
  const shared = lc.matched_shared || vendors.filter((v) => vendorTier(v) === "shared");
  const directChip = tierChip(direct, "okb lc-direct", "TD SYNNEX Direct");
  const sharedChip = tierChip(shared, "lc-shared", "TD SYNNEX Shared (DLT)");
  if (directChip) out.push(directChip);
  if (sharedChip) out.push(sharedChip);
  const gaps = lc.gaps || [];
  if (gaps.length) {
    const names = gaps.slice(0, 2).map((g) => g.name || g.key);
    const more = gaps.length > 2 ? ` +${gaps.length - 2}` : "";
    const tip = gaps.map((g) => `${g.name}: ${g.note || "Not on TD SYNNEX line card"}`).join(" · ");
    out.push(html`<span class="badge fail lc-gap-chip" title="${tip}">Not on TD SYNNEX: ${names.join(", ")}${more}</span>`);
  }
  const fitChip = creditFitBadge(lc.credit_fit, { showUnknown });
  if (fitChip) out.push(fitChip);
  return out.length ? html`${out.map((c) => html`${c} `)}` : "";
}

const NMR_TIP = "13 CFR 121.406(d): Total Small Business set-asides under the $350,000 SAT are exempt from the Nonmanufacturer Rule.";

export function nmrBadge(o) {
  if (!o || !o.nmr_exempt_sweet_spot) return "";
  return html`<span class="badge okb nmr-chip" title="${o.nmr_exempt_reason || NMR_TIP}">SBA NMR-Exempt</span>`;
}

export function trapBadges(traps) {
  return (traps || []).map((t) => html`<span class="badge warnb trap-chip" title="${t.evidence || t.label}">${t.label}</span>`);
}

/** Georgia Procurement Registry bids sit on the same board as SAM.gov notices. */
export function sourceBadge(o) {
  if (!o || o.source !== "gpr") return "";
  return html`<span class="badge" title="Georgia Procurement Registry: a state, university, K-12, or local government bid. Not a federal SAM.gov notice.">Georgia GPR</span>`;
}

export function agency(o) {
  const parts = [o.department, o.subtier, o.office].filter(Boolean);
  const uniq = parts.filter((p, i) => parts.indexOf(p) === i);
  return uniq.slice(-2).join(" · ") || "—";
}
export function place(o) {
  const st = o.resolved_state || o.pop_state;
  return [o.pop_city, st].filter(Boolean).join(", ") || (o.location_basis === "remote" ? "Remote" : "—");
}

// ------------------------------------------------------------ pieces ---
export function scoreRing(score, { size = "", bucket } = {}) {
  const s = Math.max(0, Math.min(100, Number(score) || 0));
  const r = 15.5, c = 2 * Math.PI * r;
  const cls = bucket ? (bucket === "interested" ? "" : bucket === "maybe" ? "maybe" : "low")
    : s >= 50 ? "" : s >= 35 ? "maybe" : "low";
  return html`<div class="ring ${size} ${cls}" role="img" aria-label="Score ${Math.round(s)} out of 100">
    <svg viewBox="0 0 36 36" aria-hidden="true"><circle class="track-c" cx="18" cy="18" r="${r}" fill="none" stroke-width="3"/>
    <circle class="val" cx="18" cy="18" r="${r}" fill="none" stroke-width="3" stroke-dasharray="${(c * s / 100).toFixed(2)} ${c.toFixed(2)}"/></svg>
    <span>${Math.round(s)}</span></div>`;
}

/** "+30 NAICS 238330" -> {pts: 30, text: "NAICS 238330"} */
export function parseReason(r) {
  const m = /^([+-])(\d+(?:\.\d+)?)\s+(.*)$/.exec(r || "");
  if (!m) return { pts: null, text: r || "" };
  return { pts: (m[1] === "-" ? -1 : 1) * Number(m[2]), text: m[3] };
}
export function topReasons(reasons, n = 3) {
  return (reasons || []).map(parseReason).filter((x) => x.pts && x.pts > 0)
    .sort((a, b) => b.pts - a.pts).slice(0, n);
}
export function reasonList(items) {
  return html`<ul class="reasons">${items.map((x) => html`<li><span class="pts ${x.pts < 0 ? "neg" : ""}">${x.pts > 0 ? "+" : ""}${x.pts ?? ""}</span><span>${x.text}</span></li>`)}</ul>`;
}

export function empty(title, body) {
  return html`<div class="empty"><strong>${title}</strong>${body}</div>`;
}
export const skeleton = (n = 1) => html`${Array.from({ length: n }, () => html`<div class="skeleton"></div>`)}`;

export function errorBox(err) {
  return empty("Couldn't load this.", err && err.message ? err.message : String(err));
}

let toastTimer;
export function toast(msg, { error = false } = {}) {
  let el = document.querySelector(".toast");
  if (!el) { el = document.createElement("div"); el.className = "toast"; el.setAttribute("role", "status"); document.body.append(el); }
  el.className = `toast${error ? " error" : ""}`;
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
}

export const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
export const num = (n) => Number(n || 0).toLocaleString("en-US");

// --------------------------------------------------- scan cycle wording ---
export function describeBulk(b) {
  if (!b) return null;
  if (typeof b === "string") return `SAM.gov file: ${b}`;
  if (b.skipped) return "SAM.gov file unchanged since last scan";
  const n = b.new || 0, u = b.updated || 0;
  return `Pulled the new SAM.gov file: ${num(n)} new, ${num(u)} amended postings`;
}
export function describeApi(a) {
  if (!a) return null;
  if (typeof a === "string") return a.startsWith("error") ? `Same-day SAM.gov check failed (${a.slice(7)})` : a;
  if (a.skipped) {
    const s = a.skipped;
    if (s.includes("ago")) return "Same-day SAM.gov check waiting (calls are spaced out)";
    if (s.includes("allowance")) return "Same-day SAM.gov checks used up for today";
    if (s.includes("KEY")) return "Same-day SAM.gov check off (no API key)";
    if (a.skip_kind === "invalid") return "Same-day SAM.gov check halted: API key rejected";
    if (a.skip_kind === "throttled") return "Same-day SAM.gov check paused: key throttled";
    return `Same-day SAM.gov check skipped: ${s}`;
  }
  const why = a.outcome === "rate_limited" ? " (stopped: rate limited)"
    : a.outcome === "key_invalid" ? " (stopped: key rejected)"
    : a.outcome && a.outcome.startsWith("error") ? ` (stopped: ${a.outcome.slice(7)})` : "";
  return `Same-day SAM.gov check: ${plural(a.requests || 0, "API call")}, ${num(a.new || 0)} new${why}`;
}
export function describeNotify(n) {
  if (!n || typeof n !== "object") return null;
  let bots = 0, botFail = 0, emails = 0, emailFail = 0, digest = 0;
  for (const p of Object.values(n)) {
    if (!p || typeof p !== "object") continue;
    if (p.webhook && typeof p.webhook === "object") { bots += p.webhook.sent || 0; botFail += p.webhook.failed || 0; }
    if (p.email && typeof p.email === "object") { if (p.email.ok) emails += p.email.matches || 0; else emailFail += p.email.matches || 0; }
    if (p.digest && typeof p.digest === "object" && p.digest.ok) digest += p.digest.matches || 0;
  }
  const parts = [];
  if (bots) parts.push(plural(bots, "bot alert"));
  if (emails) parts.push(`${plural(emails, "match", "matches")} emailed`);
  if (digest) parts.push(`digest with ${plural(digest, "match", "matches")}`);
  if (botFail) parts.push(`${botFail} bot alert${botFail > 1 ? "s" : ""} failed`);
  if (emailFail) parts.push(`${emailFail} email${emailFail > 1 ? "s" : ""} failed`);
  return parts.length ? parts.join(", ") : "No new alerts needed";
}
export function describeCycle(run) {
  const s = run.stats || {};
  const lines = [describeBulk(s.ingest_bulk), describeApi(s.ingest_api), describeNotify(s.notify)].filter(Boolean);
  if (run.status === "failed") lines.unshift(`Failed: ${s.error || "unknown error"}`);
  return lines;
}

// --------------------------------------------------------------- icons ---
const P = {
  brief: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
  opps: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  pipeline: '<rect x="3" y="4" width="5" height="16" rx="1"/><rect x="10" y="4" width="5" height="10" rx="1"/><rect x="17" y="4" width="4" height="6" rx="1"/>',
  activity: '<path d="M12 7v5l3 2"/><circle cx="12" cy="12" r="9"/>',
  recompete: '<path d="M20 11a8 8 0 0 0-14.9-4M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.9 4M20 20v-4h-4"/>',
  bots: '<rect x="4" y="8" width="16" height="12" rx="2"/><path d="M12 4v4M9 14h.01M15 14h.01"/>',
  settings: '<path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  alert: '<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z"/>',
  wifi: '<path d="M2 8.8a15 15 0 0 1 20 0M5 12.9a10 10 0 0 1 14 0M8.5 16.4a5 5 0 0 1 7 0M12 20h.01"/><path d="m3 3 18 18"/>',
  ext: '<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
  back: '<path d="m15 18-6-6 6-6"/>',
  chev: '<path d="m9 6 6 6-6 6"/>',
  out: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>',
  clock: '<circle cx="12" cy="13" r="8"/><path d="M12 9v4l2.5 2.5M9 2h6"/>',
  dist: '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M2 10h20M6 15h4"/>',
  portals: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M9 9v11"/>',
  radar: '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/>',
};
export const icon = (name, cls = "") => raw(`<svg class="icon ${cls}" viewBox="0 0 24 24" aria-hidden="true">${P[name] || ""}</svg>`);
