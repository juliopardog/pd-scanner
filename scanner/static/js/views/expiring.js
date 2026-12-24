// Expiring-contract radar. Georgia and VA VISN 7 contracts from USAspending
// whose current end date is inside the window. Separate from Recompete watch.
// Sync writes only the radar tables; it does not change a lead.
import { AuthError, apiUrl, get } from "../api.js";
import { empty, errorBox, fmtWhen, html, mount, setAsideBadge, skeleton, toast } from "../ui.js";

const OFFICES = [
  ["", "Any office"],
  ["VA_NCO7", "VA NCO 7"],
  ["ROBINS_AFB", "Robins AFB"],
  ["CDC_ATLANTA", "CDC"],
  ["FLETC_GLYNCO", "FLETC"],
  ["KINGS_BAY_NAVY", "Kings Bay"],
  ["FORT_MOORE", "Fort Moore"],
  ["FORT_EISENHOWER", "Fort Eisenhower"],
  ["FORT_STEWART", "Fort Stewart"],
  ["MOODY_AFB", "Moody AFB"],
  ["OTHER_GA_FED", "Other GA Fed"],
];
const WINDOWS = [
  ["30", "30d"],
  ["60", "60d"],
  ["90", "90d"],
  ["180", "180d"],
  ["", "All"],
];
const BANDS = [
  ["", "Any amount"],
  ["under_25k", "<$25K"],
  ["25k_to_75k", "$25K–$75K"],
  ["75k_to_150k", "$75K–$150K"],
  ["over_150k", "Over $150K"],
];
const BAND_LABEL = Object.fromEntries(BANDS.filter(([v]) => v));
const LANE_LABEL = {
  it_hw_av: "IT hardware & AV",
  flooring_facilities: "Flooring & facilities",
  other: "Other",
};

function readFilters(params) {
  const window = params.window === undefined ? "180" : params.window;
  return {
    office: params.office || "",
    window: WINDOWS.some(([v]) => v === window) ? window : "180",
    band: params.band || "",
    incumbent: params.incumbent || "",
    q: params.q || "",
    direct: params.direct === "1",
  };
}

function toHash(f) {
  const p = new URLSearchParams();
  if (f.office) p.set("office", f.office);
  if (f.window !== "180") p.set("window", f.window);
  if (f.band) p.set("band", f.band);
  if (f.incumbent) p.set("incumbent", f.incumbent);
  if (f.q) p.set("q", f.q);
  if (f.direct) p.set("direct", "1");
  const s = p.toString();
  return `#/expiring${s ? "?" + s : ""}`;
}

function money(v) {
  if (v == null || v === "") return "—";
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  const cents = Math.round(Math.abs(n) * 100) % 100 !== 0;
  return n.toLocaleString("en-US", {
    style: "currency", currency: "USD", minimumFractionDigits: cents ? 2 : 0, maximumFractionDigits: 2,
  });
}

function kpi(label, value, sub, hot) {
  const zero = value === 0 || value === "0" || value === "$0";
  return html`<div class="kpi ${hot ? "hot" : ""}"><div class="label">${label}</div><div class="value ${zero ? "zero" : ""}">${value}</div><div class="sub">${sub}</div></div>`;
}

function daysPill(n) {
  if (n == null) return html`<span class="badge">—</span>`;
  if (n < 0) return html`<span class="badge">Ended</span>`;
  const cls = n <= 30 ? "warnb" : n <= 90 ? "okb" : "";
  return html`<span class="badge ${cls}">${n}d left</span>`;
}

function synnexBadge(row) {
  if (row.td_synnex_tier === "direct") return html`<span class="badge okb">TD SYNNEX Direct</span>`;
  if (row.td_synnex_tier === "shared") return html`<span class="badge warnb">TD SYNNEX</span>`;
  return "";
}

function setAside(code) {
  if (!code || code === "NONE") return html`<span class="badge muted">No set-aside</span>`;
  return setAsideBadge(code);
}

function place(row) {
  const where = [row.pop_city, row.pop_state].filter(Boolean).join(", ");
  return where || "—";
}

function rowView(row) {
  const link = row.usaspending_url
    ? html`<a href="${row.usaspending_url}" target="_blank" rel="noopener noreferrer">${row.award_id}</a>`
    : html`<strong>${row.award_id}</strong>`;
  return html`<tr class="oc-row">
    <td class="keep" data-th="End date"><strong class="tabular">${row.end_date || "—"}</strong><div style="margin-top:4px">${daysPill(row.days_to_expiry)}</div></td>
    <td class="keep" data-th="Award">${link}<div class="small muted">${row.outreach_window || ""}</div></td>
    <td data-th="Office"><strong>${row.office_label || row.office_group || "—"}</strong>
      <div class="small muted">${row.awarding_office || row.awarding_sub_agency || row.awarding_agency || ""}</div>
      <div class="small muted">${place(row)}</div></td>
    <td class="keep" data-th="Amount"><strong class="tabular">${money(row.award_amount)}</strong>
      <div style="margin-top:4px">${row.dollar_band ? html`<span class="badge">${BAND_LABEL[row.dollar_band] || row.dollar_band}</span>` : ""}</div></td>
    <td data-th="Codes"><div>NAICS ${row.naics_code || "—"}</div>
      <div class="small muted">${LANE_LABEL[row.lane] || ""}</div>
      <div style="margin-top:4px">${setAside(row.set_aside)}</div></td>
    <td data-th="Incumbent"><strong>${row.incumbent_name || "Unknown"}</strong>
      <div class="small muted">${row.incumbent_uei ? html`UEI ${row.incumbent_uei}` : ""}</div></td>
    <td data-th="Description">${row.description ? html`<div class="small award-desc">${row.description}</div>` : html`<span class="muted">—</span>`}</td>
    <td data-th="TD SYNNEX">${synnexBadge(row) || html`<span class="muted small">—</span>`}</td>
  </tr>`;
}

export async function render(el, { params, ctx, isCurrent }) {
  const f = readFilters(params);
  mount(el, html`
    <div class="page-head"><div>
      <div class="label primary">Expiring contracts</div><h1>Re-Competes</h1>
    </div>
    <p class="small muted" style="margin:0;max-width:480px">Federal contracts in Georgia, plus VA VISN 7 in Alabama and South Carolina, whose current end date is coming up. From USAspending.gov. A sync does not change a lead.</p>
    </div>
    <div id="radar-kpis" class="kpis dist-kpis">${skeleton(1)}</div>
    <form class="card" id="filters" role="search" style="margin-top:16px">
      <div class="filters radar-filters">
        <div class="field"><label class="label" for="rc-office">Agency / office</label>
          <select class="input" id="rc-office" name="office">
            ${OFFICES.map(([v, t]) => html`<option value="${v}" ${v === f.office ? "selected" : ""}>${t}</option>`)}
          </select></div>
        <div class="field"><label class="label" for="rc-band">Dollar band</label>
          <select class="input" id="rc-band" name="band">
            ${BANDS.map(([v, t]) => html`<option value="${v}" ${v === f.band ? "selected" : ""}>${t}</option>`)}
          </select></div>
        <div class="field search"><label class="label" for="rc-inc">Incumbent</label>
          <input class="input" id="rc-inc" name="incumbent" type="search" placeholder="Company name" value="${f.incumbent}"></div>
        <div class="field search"><label class="label" for="rc-q">Search</label>
          <input class="input" id="rc-q" name="q" type="search" placeholder="PIID, office, or NAICS" value="${f.q}"></div>
      </div>
      <div class="filters-2">
        <div class="chips" role="group" aria-label="Expiration window">
          ${WINDOWS.map(([v, t]) => html`<button type="button" class="chip" data-window="${v}" aria-pressed="${f.window === v}">${t}</button>`)}
        </div>
        <label class="switch"><input type="checkbox" name="direct" ${f.direct ? "checked" : ""}> TD SYNNEX Direct</label>
        <button class="btn" type="button" id="rc-sync">Sync Now</button>
      </div>
    </form>
    <p class="small muted" id="rc-status" style="margin:12px 0"></p>
    <div id="radar-body">${skeleton(3)}</div>`);

  const body = el.querySelector("#radar-body");
  const kpis = el.querySelector("#radar-kpis");
  const statusEl = el.querySelector("#rc-status");
  let syncing = false;

  function go(next) {
    const hash = toHash(next);
    if (location.hash !== hash) ctx.navigate(hash);
  }

  function readForm() {
    const form = el.querySelector("#filters");
    const data = new FormData(form);
    return {
      office: String(data.get("office") || ""),
      window: f.window,
      band: String(data.get("band") || ""),
      incumbent: String(data.get("incumbent") || "").trim(),
      q: String(data.get("q") || "").trim(),
      direct: form.querySelector('[name="direct"]').checked,
    };
  }

  async function load() {
    const query = {
      office: f.office || undefined,
      window: f.window || undefined,
      dollar_band: f.band || undefined,
      incumbent: f.incumbent || undefined,
      q: f.q || undefined,
      td_synnex_direct: f.direct ? "1" : undefined,
    };
    let list, status;
    try {
      [list, status] = await Promise.all([
        get("/api/recompetes", query),
        get("/api/recompetes/status"),
      ]);
    } catch (err) {
      if (!isCurrent()) return;
      mount(kpis, "");
      mount(body, errorBox(err));
      return;
    }
    if (!isCurrent()) return;
    const sum = list.summary || {};
    const within90 = (sum.by_window && sum.by_window["90"]) || 0;
    mount(kpis, html`
      ${kpi("Total expiring contracts", sum.total ?? 0, f.window ? `Inside ${f.window} days` : "Everything stored")}
      ${kpi("Total obligation", money(sum.total_obligation || 0), "Award amounts in this list")}
      ${kpi("Expiring ≤ 90d", within90, "Current end date within 90 days", within90 > 0)}
      ${kpi("TD SYNNEX Direct", sum.td_synnex_direct_count ?? 0, "Direct brands on the description")}`);
    const latest = status && status.latest;
    if (!latest) {
      statusEl.textContent = "No USAspending sync has run yet.";
    } else {
      const when = latest.finished_at ? fmtWhen(latest.finished_at) : "";
      const err = latest.status === "failed" && latest.error ? ` ${latest.error}` : "";
      statusEl.textContent = `Last sync ${latest.status}${when ? " · " + when : ""}.${err}`;
    }
    const items = list.items || [];
    if (!latest && !items.length) {
      mount(body, empty("No sync has run yet.", "Sync Now pulls expiring Georgia and VISN 7 contracts from USAspending. Nothing already on the board is changed."));
      return;
    }
    if (!items.length) {
      mount(body, empty("No contracts match these filters.", "Widen the expiration window or clear a filter. Contracts already saved stay in the radar."));
      return;
    }
    mount(body, html`<section class="card awards-card"><div class="oc-wrap"><table class="oc-table radar-table"><thead><tr>
      <th>End date</th><th>Award</th><th>Office</th><th>Amount</th><th>NAICS</th><th>Incumbent</th><th>Description</th><th>TD SYNNEX</th>
    </tr></thead><tbody>${items.map(rowView)}</tbody></table></div></section>`);
  }

  el.querySelector("#filters").addEventListener("change", () => go(readForm()));
  el.querySelector("#filters").addEventListener("submit", (ev) => { ev.preventDefault(); go(readForm()); });
  el.querySelectorAll("[data-window]").forEach((btn) => {
    btn.addEventListener("click", () => go({ ...readForm(), window: btn.dataset.window }));
  });
  el.querySelector("#rc-sync").addEventListener("click", async () => {
    if (syncing) return;
    syncing = true;
    const btn = el.querySelector("#rc-sync");
    btn.disabled = true;
    btn.textContent = "Syncing…";
    try {
      const resp = await fetch(apiUrl("/api/recompetes/sync"), {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: "{}",
      });
      let run = null;
      try { run = await resp.json(); } catch { /* empty */ }
      if (resp.status === 401) {
        window.dispatchEvent(new CustomEvent("pd:auth"));
        throw new AuthError("Please sign in.");
      }
      if (!isCurrent()) return;
      if (!resp.ok) {
        const msg = (run && (run.error || run.detail)) || "USAspending could not be reached.";
        toast(typeof msg === "string" ? msg : "USAspending could not be reached.", { error: true });
        await load();
        return;
      }
      const n = (run && run.upserted_count) ?? 0;
      toast(`Sync finished. ${n} contract${n === 1 ? "" : "s"} saved.`);
      await load();
    } catch (err) {
      if (!isCurrent() || err instanceof AuthError) return;
      toast(err.message || "USAspending could not be reached.", { error: true });
    } finally {
      syncing = false;
      if (isCurrent() && btn) {
        btn.disabled = false;
        btn.textContent = "Sync Now";
      }
    }
  });
  await load();
}
