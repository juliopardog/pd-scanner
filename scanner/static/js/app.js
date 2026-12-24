// Shell, router, system status. Views live in ./views/*.js and are loaded on demand.
import { api, AuthError, get, net } from "./api.js";
import { ago, esc, fmtWhen, html, icon, mount, untilText } from "./ui.js";

const NAV = [
  ["brief", "Brief", "brief"],
  ["needs", "Needs the team", "alert", "Needs"],
  ["approvals", "Approvals", "check", "Approve"],
  ["opportunities", "Opportunities", "opps", "Opps"],
  ["pipeline", "Pipeline", "pipeline"],
  ["readiness", "Readiness", "clock", "Ready"],
  ["distributors", "Distributors", "dist", "Dist"],
  ["portals", "Portals & Accounts", "portals", "Portals"],
  ["expiring", "Re-Competes", "radar", "Radar"],
  ["activity", "Activity", "activity"],
  ["gpr", "Georgia", "pop", "GPR"],
  ["bots", "Bots", "bots"],
  ["settings", "Settings", "settings"],
];
const VIEWS = {
  brief: "./views/brief.js", opportunities: "./views/opportunities.js", opp: "./views/detail.js",
  pipeline: "./views/pipeline.js", activity: "./views/activity.js", bots: "./views/bots.js",
  settings: "./views/settings.js",
  gpr: "./views/gpr.js",
  needs: "./views/needs.js",
  approvals: "./views/approvals.js",
  recompetes: "./views/recompetes.js",
  distributors: "./views/distributors.js",
  portals: "./views/portals.js",
  expiring: "./views/expiring.js",
  readiness: "./views/readiness.js",
  buyers: "./views/buyers.js",
};
const NAV_OF = { opp: "opportunities", recompetes: "expiring", buyers: "expiring" };

const state = { system: null, user: null, pendingProposals: 0, needsJulio: 0, approvals: 0, settings: null };
let root, contentEl, bannerEl, routeToken = 0, sysTimer;

// ------------------------------------------------------------- routing ---
export function parseHash() {
  const h = location.hash.replace(/^#\/?/, "");
  const [path, query = ""] = h.split("?");
  const [slug, ...rest] = path.split("/");
  const name = slug === "re-competes" ? "expiring" : slug;
  return { name: VIEWS[name] ? name : "brief", arg: rest.map(decodeURIComponent).join("/") || null,
           params: Object.fromEntries(new URLSearchParams(query)), query: new URLSearchParams(query) };
}
export function navigate(hash, { replace = false } = {}) {
  if (replace) history.replaceState(null, "", hash); else location.hash = hash;
  if (replace) route();
}

const ctx = {
  state, navigate,
  refreshSystem: () => loadSystem(),
  async settings() { if (!state.settings) state.settings = await get("/settings"); return state.settings; },
  setPending(n) { state.pendingProposals = n; paintNavCounts(); },
  setNeeds(n) { state.needsJulio = n; paintNavCounts(); },
  setApprovals(n) { state.approvals = n; paintNavCounts(); },
};

async function route() {
  const r = parseHash();
  const token = ++routeToken;
  const active = NAV_OF[r.name] || r.name;
  root.querySelectorAll("[data-nav]").forEach((a) => {
    if (a.dataset.nav === active) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  // #/expiring and #/recompetes share the single Re-Competes tab (sub-tabs in the hub).
  const view = ["expiring", "recompetes", "buyers"].includes(r.name) ? "./views/recompetes_hub.js" : VIEWS[r.name];
  const mod = await import(view);
  if (token !== routeToken) return;
  contentEl.innerHTML = "";
  contentEl.focus({ preventScroll: true });
  window.scrollTo(0, 0);
  try {
    await mod.render(contentEl, { ...r, ctx, isCurrent: () => token === routeToken });
  } catch (err) {
    if (err instanceof AuthError) return;
    if (token === routeToken) mount(contentEl, html`<div class="empty"><strong>Something went wrong loading this page.</strong>${err.message || err}</div>`);
    console.error(err);
  }
}

// -------------------------------------------------------------- shell ---
const brandMark = html`<span class="mark" aria-hidden="true">PD</span>`;

function shell() {
  mount(root, html`
    <div class="shell">
      <aside class="sidebar" aria-label="Main">
        <a class="brand" href="#/brief">${brandMark}<span><span class="brand-name">Pardo Digital</span><span class="brand-sub">OPPORTUNITY COMMAND</span></span></a>
        <nav class="nav">
          ${NAV.map(([id, label, ic]) => html`<a href="#/${id}" data-nav="${id}">${icon(ic)}<span>${label}</span><span class="count" data-count="${id}" hidden></span></a>`)}
        </nav>
        <div class="sidebar-foot">
          <div class="label">Signed in</div>
          <div class="row" style="justify-content:space-between;margin-top:4px">
            <span class="small">${state.user || "julio"}</span>
            <button class="btn ghost sm" data-action="logout">${icon("out")}Sign out</button>
          </div>
        </div>
      </aside>
      <div class="main">
        <header class="topbar">
          <a class="mobile-brand" href="#/brief" aria-label="Pardo Digital home">${brandMark}</a>
          <span class="pill" id="status-pill" role="status"><span class="dot"></span><span>Checking…</span></span>
          <span class="scan-line" id="scan-line"></span>
          <span class="spacer"></span>
        </header>
        <div id="banners"></div>
        <main class="content" id="content" tabindex="-1"></main>
      </div>
    </div>
    <nav class="tabbar" aria-label="Main">
      ${NAV.map(([id, label, ic, short]) => html`<a href="#/${id}" data-nav="${id}">${icon(ic)}<span>${short || label}</span><span class="count" data-count="${id}" hidden></span></a>`)}
    </nav>`);
  contentEl = root.querySelector("#content");
  bannerEl = root.querySelector("#banners");
  root.querySelector("[data-action=logout]").addEventListener("click", logout);
}

function paintNavCounts() {
  root.querySelectorAll('[data-count="needs"]').forEach((el) => {
    el.hidden = !state.needsJulio;
    el.textContent = state.needsJulio;
    el.title = `${state.needsJulio} proposal(s) and question(s) waiting on the team`;
  });
  root.querySelectorAll('[data-count="approvals"]').forEach((el) => {
    el.hidden = !state.approvals;
    el.textContent = state.approvals;
    el.title = `${state.approvals} staged item(s) waiting for your OK`;
  });
  root.querySelectorAll('[data-count="bots"]').forEach((el) => {
    el.hidden = !state.pendingProposals;
    el.textContent = state.pendingProposals;
    el.title = `${state.pendingProposals} proposal(s) waiting for review`;
  });
}

const STATUS_TEXT = { ok: "All systems normal", degraded: "Degraded", down: "Scanner down" };

function paintStatus() {
  const s = state.system;
  const pill = root.querySelector("#status-pill");
  const line = root.querySelector("#scan-line");
  if (!pill) return;
  if (!s) { pill.className = "pill"; return; }
  pill.className = `pill ${s.status}`;
  pill.innerHTML = `<span class="dot"></span><span>${esc(STATUS_TEXT[s.status] || s.status)}</span>`;
  const next = s.next_cycle_at ? ` · next ${untilText(s.next_cycle_at)}` : "";
  line.textContent = s.last_cycle_at ? `Last scan ${ago(s.last_cycle_at)}${next}` : "No scans recorded yet";
  line.title = s.last_cycle_at ? `Last scan started ${fmtWhen(s.last_cycle_at)} Eastern` : "";
  paintBanners();
}

function paintBanners() {
  if (!bannerEl) return;
  const s = state.system;
  let out = "";
  if (net.offlineSince) {
    const at = net.lastDataAt ? `showing data from ${fmtWhen(net.lastDataAt)}` : "nothing saved for this page yet";
    out += html`<div class="banner offline" role="status">${icon("wifi")}<div><strong>Offline</strong> — ${at}. It will refresh when you're back online.</div></div>`;
  }
  if (s && s.status !== "ok" && s.problems && s.problems.length) {
    out += html`<div class="banner ${s.status}" role="alert">${icon("alert")}<div><strong>${s.status === "down" ? "Scanner down." : "Needs attention."}</strong>
      ${s.problems.length === 1 ? html` ${s.problems[0]}` : html`<ul>${s.problems.map((p) => html`<li>${p}</li>`)}</ul>`}</div></div>`;
  }
  bannerEl.innerHTML = out;
}

async function loadSystem() {
  try { state.system = await get("/system"); } catch (err) { if (!(err instanceof AuthError)) console.warn(err); }
  paintStatus();
  return state.system;
}

async function loadCounts() {
  try { const b = await get("/bots"); state.pendingProposals = b.pending_proposals; paintNavCounts(); } catch { /* ignore */ }
  try { const n = await get("/needs-julio"); state.needsJulio = n.counts.proposals + n.counts.questions; paintNavCounts(); } catch { /* ignore */ }
  try { const a = await get("/actions", { status: "pending", limit: 1 }); state.approvals = a.pending_count; paintNavCounts(); } catch { /* ignore */ }
}

// --------------------------------------------------------------- auth ---
async function showLogin(message) {
  clearInterval(sysTimer);
  const mod = await import("./views/login.js");
  mod.render(root, { message, onDone: start });
}

async function logout() {
  try { await api("/auth/logout", { method: "POST", body: {} }); } catch { /* ignore */ }
  const { forgetAll } = await import("./api.js");
  forgetAll();
  state.user = null; state.system = null; state.settings = null;
  showLogin("You're signed out.");
}

async function start() {
  try {
    const me = await api("/auth/me", { cache: false });
    state.user = me.user;
  } catch (err) {
    if (err instanceof AuthError || err.status === 401) return showLogin();
    // offline on first load: show what we have
  }
  shell();
  if (!location.hash) history.replaceState(null, "", "#/brief");
  await loadSystem();
  loadCounts();
  route();
  clearInterval(sysTimer);
  sysTimer = setInterval(loadSystem, 60_000);
}

window.addEventListener("hashchange", () => { if (contentEl) route(); });
window.addEventListener("pd:auth", () => showLogin("Your session ended. Please sign in again."));
window.addEventListener("pd:offline", paintBanners);
window.addEventListener("pd:online", paintBanners);
document.addEventListener("visibilitychange", () => { if (!document.hidden && contentEl) loadSystem(); });

if ("serviceWorker" in navigator) {
  // Relative to this file, so it works at /app/ and behind a prefix (/scanner/app/).
  const appDir = new URL("../", import.meta.url);
  navigator.serviceWorker.register(new URL("sw.js", appDir).href, { scope: appDir.pathname }).catch(() => {});
}

root = document.getElementById("root");
start();
