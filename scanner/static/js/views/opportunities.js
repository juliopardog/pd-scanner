import { get } from "../api.js";
import {
  agency, bucketBadge, captureBadge, due, empty, errorBox, html, LABELS, labelBadge, laneBadge, LANES, linecardBadges,
  mount, fastWinBadge, nmrBadge, num, originBadge, place, REJECT, samCancelledBadge, scoreRing, setAsideBadge, skeleton, sourceBadge,
  trackName, trapBadges,
} from "../ui.js";
import { compsLine } from "./awardintel.js";
import { waitingBadge } from "./common.js";

const SET_ASIDES = { sdvosb: ["SDVOSBC", "SDVOSBS"], va: ["VSA", "VSS"], sb: ["SBA", "SBP"] };
const PAGE = 50;
const RESEARCH_TAB = "Market Research - Review Later";
const REJECTED_TAB = "Rejected Notices";
const BACKFILL_TAB = "E-Rate Backfill";      // older Form 470s held off the lists (scanner/erate/backfill.py)
const PASSED = ["no_bid", "not_interested", "lost", "not_useful", "cancelled"];


// Dec 22 sourcing verdict: can Pardo buy every brand this lead names?
const SOURCING_CLASS = { all_sourceable: "okb", needs_second_distributor: "warnb", locked_channel: "fail" };
function sourcingBadge(v) {
  if (!v || !SOURCING_CLASS[v.status]) return "";
  return html`<span class="badge ${SOURCING_CLASS[v.status]}" title="${v.note}">${v.label}</span>`;
}

function readFilters(params) {
  return {
    q: params.q || "", bucket: (params.bucket || "interested,maybe").split(",").filter(Boolean),
    nu: params.nu === "1", passed: params.passed === "1", track: params.track || "", state: params.state || "", sa: params.sa || "",
    due: params.due || "", label: params.label || "", sort: params.sort || "score",
    lane: params.lane || "", samc: params.samc || "", lc: params.lc || "", cfit: params.cfit || "",
    tier: params.tier || "", fast_win: params.fast_win === "1", nmr: params.nmr === "1", traps: params.traps || "",
    view: ["rejected", "backfill"].includes(params.tab) ? params.tab : (params.pursuit === "capture" ? "capture" : "bid"),
  };
}

function toHash(f) {
  const p = new URLSearchParams();
  if (f.q) p.set("q", f.q);
  const b = f.bucket.join(",");
  if (b && b !== "interested,maybe") p.set("bucket", b);
  for (const k of ["track", "state", "sa", "due", "label", "lane", "samc", "lc", "cfit", "tier", "traps"]) if (f[k]) p.set(k, f[k]);
  if (f.fast_win) p.set("fast_win", "1");
  if (f.nmr) p.set("nmr", "1");
  if (f.view === "rejected" || f.view === "backfill") p.set("tab", f.view);
  else if (f.view === "capture") p.set("pursuit", "capture");
  if (f.nu) p.set("nu", "1");
  if (f.passed) p.set("passed", "1");
  if (f.sort !== "score") p.set("sort", f.sort);
  const s = p.toString();
  return `#/opportunities${s ? "?" + s : ""}`;
}

function signalParams(f) {
  return {
    line_card_tier: f.tier || undefined,
    fast_win: f.fast_win ? 1 : undefined,
    nmr_sweet_spot: f.nmr ? 1 : undefined,
    has_traps: f.traps === "has" ? 1 : undefined,
    exclude_traps: f.traps === "hide" ? 1 : undefined,
  };
}

function apiParams(f, offset) {
  const buckets = [...f.bucket];
  if (f.nu && !buckets.includes("not_useful")) buckets.push("not_useful");
  if (f.view === "rejected") {
    return {
      rejected: true, q: f.q, track: f.track, state: f.state,
      set_aside: f.sa ? SET_ASIDES[f.sa] : undefined, sort: f.sort, limit: PAGE, offset,
      sam_cancelled: f.samc ? f.samc === "1" : undefined,
      ...signalParams(f),
    };
  }
  if (f.view === "backfill") {
    return {
      backfill: "only", bucket: ["interested", "maybe", "not_useful"], open_only: false,
      q: f.q, track: f.track, state: f.state, lane: f.lane ? [f.lane] : undefined, due_within_days: f.due,
      ...signalParams(f), sort: f.sort, limit: PAGE, offset,
    };
  }
  return {
    bucket: buckets.length ? buckets : ["interested", "maybe"], q: f.q, track: f.track, state: f.state,
    set_aside: f.sa ? SET_ASIDES[f.sa] : undefined, due_within_days: f.due, labels: f.label === "chosen" ? ["bid", "interested", "research"] : f.label ? [f.label] : undefined,
    lane: f.lane ? [f.lane] : undefined, pursuit: f.view === "capture" ? "capture" : "bid",
    linecard_match: f.lc === "match" ? true : f.lc === "none" ? false : undefined,
    has_gap: f.lc === "gap" ? true : undefined,
    credit_fit: f.cfit || undefined,
    ...signalParams(f),
    sort: f.sort, limit: PAGE, offset, open_only: true,
    // a lead tracked by hand (Bid or Research) stays listed whatever its score or SAM date
    keep_pinned: true,
    // hide ones you decided against, unless asked (or you filter by that label)
    exclude_labels: f.passed || f.label ? undefined : PASSED,
    // also leads a bot already passed on (its no-bid counts once the hold is over)
    hide_decided: f.passed || f.label ? undefined : true,
    sam_cancelled: f.samc ? f.samc === "1" : undefined,
  };
}

const sel = (name, label, value, opts) => html`
  <div class="field"><label class="label" for="f-${name}">${label}</label>
  <select class="input" id="f-${name}" name="${name}">
    ${opts.map(([v, t]) => html`<option value="${v}" ${String(v) === String(value) ? "selected" : ""}>${t}</option>`)}
  </select></div>`;

function jevChip(o) {
  if (o.jev_fit == null) return "";
  const f = Math.round(o.jev_fit);
  const cls = f >= 60 ? "okb" : f >= 40 ? "warnb" : "muted";
  const it = o.jev_line === "cloud_it" && o.jev_it_remote != null ? ` · remote IT ${Math.round(o.jev_it_remote * 100)}%`
    : o.jev_line === "it_hardware" && o.jev_cots_it != null ? ` · IT product ${Math.round(o.jev_cots_it * 100)}%` : "";
  return html`<span class="badge ${cls} jev-chip" title="Jev fit for Pardo (0–100), second opinion">Jev ${f}${it}</span>`;
}

function tagLine(o) {
  const who = o.source === "gpr" ? sourceBadge(o) : originBadge(o);
  const bits = [who, fastWinBadge(o), nmrBadge(o), trapBadges(o.traps), linecardBadges(o.linecard), sourcingBadge(o.sourcing)].filter((b) => b && (!Array.isArray(b) || b.length));
  return bits.length ? html`<div class="s tags">${bits}</div>` : "";
}

function row(o) {
  return html`
  <a class="orow" href="#/opp/${encodeURIComponent(o.notice_id)}">
    <div class="c-score">${scoreRing(o.score, { size: "sm", bucket: o.bucket })}</div>
    <div class="c-title"><div class="t">${o.title}</div><div class="s">${agency(o)} ${jevChip(o)} ${laneBadge(o.lane)} ${captureBadge(o.pursuit)} ${o.rejection_reason ? labelBadge(o.rejection_reason) : ""} ${waitingBadge(o)} ${samCancelledBadge(o)}</div>
      ${tagLine(o)}
      ${o.rejection_note ? html`<div class="s">${o.rejection_note}</div>` : ""}
      ${compsLine(o.comps, "s")}
      ${o.bucket === "not_useful" ? html`<div class="reject">rejected: ${REJECT[o.rejected_by] || o.rejected_by || "score below 35"}</div>` : ""}</div>
    <div class="c-meta">
      <span class="c-sa">${setAsideBadge(o.set_aside_code)}</span>
      <span class="c-track"><span class="small">${trackName(o.track)}</span></span>
      <span class="c-state"><span class="badge">${o.resolved_state || "—"}</span></span>
      <span class="c-due">${due(o.response_deadline, { of: o })}</span>
      <span class="c-label">${o.label ? labelBadge(o.label) : o.bucket !== "interested" ? bucketBadge(o.bucket) : ""}</span>
    </div>
  </a>`;
}

export async function render(el, { params, ctx, isCurrent }) {
  const f = readFilters(params);
  let settings = null;
  try { settings = await ctx.settings(); } catch { /* fall back to defaults */ }
  if (!isCurrent()) return;
  const states = Object.keys(settings?.profile?.geography?.states || { GA: 1, AL: 1, FL: 1, SC: 1, NC: 1, TN: 1, MS: 1 });
  const tracks = Object.entries(settings?.profile?.tracks || {}).map(([k, t]) => [k, t.label || trackName(k)]);

  mount(el, html`
    <div class="page-head"><div><div class="label primary">02 / Opportunities</div><h1>Opportunities</h1></div>
      <div class="muted small" id="total"></div></div>
    <div class="tabs" role="tablist" id="pursuit-tabs" aria-label="Bids or market research">
      <button type="button" role="tab" data-view="bid" aria-selected="${f.view === "bid"}">$ Revenue · Bids</button>
      <button type="button" role="tab" data-view="capture" aria-selected="${f.view === "capture"}">${RESEARCH_TAB} <span class="tabular" id="research-count"></span></button>
      <button type="button" role="tab" data-view="rejected" aria-selected="${f.view === "rejected"}">${REJECTED_TAB} <span class="tabular" id="rejected-count"></span></button>
      <button type="button" role="tab" data-view="backfill" aria-selected="${f.view === "backfill"}" title="Older E-Rate forms added in one catch-up. One moves to the normal lists when it scores 55 or more and is due in 7 days or more.">${BACKFILL_TAB} <span class="tabular" id="backfill-count"></span></button>
    </div>
    <form class="card" id="filters" role="search">
      <div class="filters">
        <div class="field search"><label class="label" for="f-q">Search</label>
          <input class="input" id="f-q" name="q" type="search" placeholder="Title, description or solicitation #" value="${f.q}"></div>
        ${sel("track", "Track", f.track, [["", "Any track"], ...(tracks.length ? tracks : [["cloud_it", "Cloud & IT"], ["flooring", "Commercial Flooring"]])])}
        ${sel("lane", "Lane", f.lane, [["", "Any lane"], ...Object.entries(LANES).map(([k, t]) => [k, `${k} · ${t}`])])}
        ${sel("state", "State", f.state, [["", "Any state"], ...states.map((s) => [s, s])])}
        ${sel("sa", "Set-aside", f.sa, [["", "Any set-aside"], ["sdvosb", "SDVOSB"], ["va", "VA veteran"], ["sb", "Small business"]])}
        ${sel("due", "Due within", f.due, [["", "Any time"], ["7", "7 days"], ["14", "14 days"], ["30", "30 days"]])}
        ${sel("label", "Your label", f.label, [["", "Any"], ["chosen", "Pursuing or interested"], ...Object.entries(LABELS)])}
        ${sel("samc", "SAM.gov status", f.samc, [["", "Any"], ["1", "Cancelled on SAM.gov"], ["0", "Not cancelled"]])}
        ${sel("lc", "TD SYNNEX", f.lc, [["", "Any"], ["match", "On TD SYNNEX line card"], ["gap", "Not on TD SYNNEX (gap)"], ["none", "No line-card match"]])}
        ${sel("tier", "Line-card tier", f.tier, [["", "Any tier"], ["direct", "TD SYNNEX Direct"], ["shared", "TD SYNNEX Shared (DLT)"], ["none", "Not on card"]])}
        ${sel("cfit", "$25K credit fit", f.cfit, [["", "Any"], ["fits", "$25K Credit Fit"], ["borderline", "Near $25K Credit Limit"], ["over", "Over $25K Credit"], ["unknown", "Credit Fit Unknown"]])}
        ${sel("traps", "Traps", f.traps, [["", "Any"], ["has", "Has a trap"], ["hide", "Hide traps"]])}
        ${sel("sort", "Sort by", f.sort, [["score", "Best score"], ["deadline", "Deadline"], ["posted", "Newest posted"], ["updated", "Recently changed"], ["jev", "Jev fit"]])}
      </div>
      <div class="filters-2">
        <div class="chips" role="group" aria-label="Buckets">
          <button type="button" class="chip" data-bucket="interested" aria-pressed="${f.bucket.includes("interested")}">Interested · 50+</button>
          <button type="button" class="chip" data-bucket="maybe" aria-pressed="${f.bucket.includes("maybe")}">Maybe · 35–49</button>
          <button type="button" class="chip" data-fast-win aria-pressed="${f.fast_win}">Fast-Win ≤$25K</button>
          <button type="button" class="chip" data-nmr="1" aria-pressed="${f.nmr}" title="13 CFR 121.406(d): Total Small Business set-asides under the $350,000 SAT are exempt from the Nonmanufacturer Rule.">SBA NMR-Exempt</button>
        </div>
        <label class="switch"><input type="checkbox" name="nu" ${f.nu ? "checked" : ""}> Include not useful (shows why each was rejected)</label>
        <label class="switch"><input type="checkbox" name="passed" ${f.passed ? "checked" : ""}> Show ones I passed on (No-bid, Not interested, Lost, Not useful, Cancelled)</label>
      </div>
    </form>
    <div class="card flush otable" id="table">
      <div class="orow head label" aria-hidden="true"><span>Score</span><span>Opportunity</span><span>Set-aside</span><span class="c-track">Track</span><span class="c-state">State</span><span class="c-due">Deadline</span><span class="c-label">Status</span></div>
      <div id="rows">${skeleton(2)}</div>
    </div>
    <div class="load-more"><button class="btn ghost" id="more" hidden>Load more</button></div>`);

  const rowsEl = el.querySelector("#rows"), moreBtn = el.querySelector("#more"), totalEl = el.querySelector("#total");
  const countEl = el.querySelector("#research-count");
  let offset = 0, loadToken = 0;

  const rejectedCountEl = el.querySelector("#rejected-count");
  const backfillCountEl = el.querySelector("#backfill-count");

  function paintTabs() {
    el.querySelectorAll("[data-view]").forEach((b) => {
      b.setAttribute("aria-selected", String(b.dataset.view === f.view));
    });
  }

  async function load(reset) {
    const token = ++loadToken;
    if (reset) { offset = 0; rowsEl.innerHTML = String(skeleton(1)); }
    const countParams = apiParams({ ...f, view: "capture" }, 0);
    countParams.limit = 1;
    const rejectedParams = apiParams({ ...f, view: "rejected" }, 0);
    rejectedParams.limit = 1;
    const backfillParams = apiParams({ ...f, view: "backfill" }, 0);
    backfillParams.limit = 1;
    let data, research, rejectedList, backfillList;
    try {
      [data, research, rejectedList, backfillList] = await Promise.all([
        get("/opportunities", apiParams(f, offset)),
        reset ? get("/opportunities", countParams) : null,
        reset ? get("/opportunities", rejectedParams) : null,
        reset ? get("/opportunities", backfillParams) : null,
      ]);
    }
    catch (err) { if (token === loadToken) mount(rowsEl, html`<div style="padding:16px">${errorBox(err)}</div>`); return; }
    if (token !== loadToken || !isCurrent()) return;
    if (research) countEl.textContent = `(${num(research.total)})`;
    if (backfillList) backfillCountEl.textContent = `(${num(backfillList.total)})`;
    if (rejectedList) rejectedCountEl.textContent = `(${num(rejectedList.total)})`;
    const items = data.items.map(row).join("");
    if (reset) rowsEl.innerHTML = items; else rowsEl.insertAdjacentHTML("beforeend", items);
    offset += data.items.length;
    totalEl.textContent = `${num(data.total)} match${data.total === 1 ? "" : "es"}`;
    moreBtn.hidden = offset >= data.total;
    if (!data.total) {
      const sys = ctx.state.system || {};
      mount(rowsEl, html`<div style="padding:16px">${empty("Nothing matches these filters.",
        html`The scanner is tracking ${num(sys.total_notices)} notices${f.nu ? "" : " — turn on “Include not useful” to see rejected ones and why"}. Try clearing a filter.`)}</div>`);
    }
  }

  const form = el.querySelector("#filters");
  let typing;
  const apply = () => { history.replaceState(null, "", toHash(f)); load(true); };
  form.addEventListener("submit", (e) => { e.preventDefault(); f.q = form.q.value.trim(); apply(); });
  form.addEventListener("input", (e) => {
    if (e.target.name === "q") { clearTimeout(typing); typing = setTimeout(() => { f.q = form.q.value.trim(); apply(); }, 350); }
  });
  form.addEventListener("change", (e) => {
    const t = e.target;
    if (t.name === "nu") f.nu = t.checked;
    else if (t.name === "passed") f.passed = t.checked;
    else if (t.name && t.name !== "q") f[t.name] = t.value;
    else return;
    apply();
  });
  form.addEventListener("click", (e) => {
    if (e.target.closest("[data-fast-win]")) {
      f.fast_win = !f.fast_win;
      e.target.closest("[data-fast-win]").setAttribute("aria-pressed", String(f.fast_win));
      apply();
      return;
    }
    const nmr = e.target.closest("[data-nmr]");
    if (nmr) {
      f.nmr = nmr.getAttribute("aria-pressed") !== "true";
      nmr.setAttribute("aria-pressed", String(f.nmr));
      apply();
      return;
    }
    const c = e.target.closest("[data-bucket]");
    if (!c) return;
    const b = c.dataset.bucket, on = c.getAttribute("aria-pressed") !== "true";
    c.setAttribute("aria-pressed", String(on));
    f.bucket = on ? [...new Set([...f.bucket, b])] : f.bucket.filter((x) => x !== b);
    apply();
  });
  moreBtn.addEventListener("click", () => load(false));
  el.querySelector("#pursuit-tabs").addEventListener("click", (e) => {
    const b = e.target.closest("[data-view]");
    if (!b || b.dataset.view === f.view) return;
    f.view = b.dataset.view;
    paintTabs();
    apply();
  });
  load(true);
}
