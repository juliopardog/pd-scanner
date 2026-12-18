import { api, del, patch, post } from "../api.js";
import { html, mount, errorBox, skeleton } from "../ui.js";

const endpoint = "/api/portals";
const categories = { federal: "Federal", state: "State", local: "Local", distributor: "Distributor", oem: "OEM" };
const statuses = { approved: "Approved", pending: "Pending", action_needed: "Action Needed" };
const fields = {
  state_region: "State / Region", supplier_account_id: "Supplier / Account ID",
  naics_nigp_loaded: "NAICS / NIGP loaded", email_alert_status: "Email alerts", notes: "Notes",
};
const notice = html`<p class="portal-warning"><strong>Credentials stay in Julio’s Vault.</strong>
  Never store passwords, API keys, tokens, or secrets here. Use public links and non-sensitive IDs only.</p>`;

function safeLink(value) {
  if (!/^https?:\/\/[^/?#\s]+/i.test(value) || /[\\\s]/.test(value)) return null;
  try {
    const url = new URL(value);
    return url.hostname && !url.username && !url.password && !value.split("/")[2].includes("@") ? url.href : null;
  } catch { return null; }
}

function card(p) {
  const href = safeLink(p.portal_url);
  return html`<article class="card">
    <div class="chips"><span class="pill">${categories[p.category]}</span>
      <span class="pill portal-${p.status}">${statuses[p.status]}</span></div>
    <h2>${href ? html`<a href="${href}" target="_blank" rel="noopener noreferrer">${p.name} ↗</a>` : p.name}</h2>
    <dl>${Object.entries(fields).map(([key, label]) => html`<dt class="small muted">${label}</dt><dd>${p[key] || "—"}</dd>`)}</dl>
    <div class="chips"><button class="btn sm" data-edit="${p.id}">Edit</button>
      <button class="btn sm danger" data-delete="${p.id}">Delete</button></div>
  </article>`;
}

function pills(key, labels) {
  return html`<div class="chips" role="group" aria-label="${key}">
    ${Object.entries({ "": "All", ...labels }).map(([value, label]) => html`
      <button class="chip" data-filter="${key}" value="${value}" aria-pressed="${String(!value)}">${label}</button>`)}
  </div>`;
}

function selectField(key, label, options, selected) {
  return html`<label>${label}<select name="${key}" required>
    ${Object.entries(options).map(([value, text]) => html`<option value="${value}" ${value === selected ? "selected" : ""}>${text}</option>`)}
  </select></label>`;
}

export async function render(el, { isCurrent }) {
  mount(el, html`<section class="portal-view">
    <div class="page-head"><h1>Portals &amp; Accounts</h1><button class="btn primary" data-add>Add Portal</button></div>
    ${notice}<div data-summary>${skeleton(1)}</div>
    ${pills("category", categories)}${pills("status", statuses)}
    <input type="search" placeholder="Search portals, IDs, codes or notes" aria-label="Search portals" autocomplete="off">
    <div role="alert"></div><div class="small muted" aria-live="polite"></div>
    <div class="portal-grid"></div><dialog class="card" aria-labelledby="portal-title"></dialog>
  </section>`);
  const root = el.querySelector(".portal-view");
  const dialog = root.querySelector("dialog");
  const search = root.querySelector("input");
  const alert = root.querySelector('[role="alert"]');
  const filters = { category: "", status: "" };
  let items = [];

  function paint() {
    const q = search.value.trim().toLowerCase();
    const rows = items.filter(p => (!filters.category || filters.category === p.category)
      && (!filters.status || filters.status === p.status)
      && ["name", "portal_url", ...Object.keys(fields)].some(k => (p[k] || "").toLowerCase().includes(q)));
    root.querySelector("[aria-live]").textContent = items.length ? `Showing ${rows.length} of ${items.length}` : "Add your first portal above.";
    mount(root.querySelector(".portal-grid"), rows.map(card));
  }

  async function load() {
    alert.textContent = "";
    try {
      const data = await api(endpoint, { cache: false });
      if (!isCurrent()) return;
      items = data.items;
      const s = data.summary;
      mount(root.querySelector("[data-summary]"), html`<div class="kpis dist-kpis">
        ${Object.entries({ total: "Total portals", ...statuses }).map(([key, label]) => html`
          <div class="kpi"><div class="label">${label}</div><div class="value">${key === "total" ? s.total : s.by_status[key]}</div></div>`)}
      </div>`);
      paint();
    } catch (err) {
      mount(root.querySelector("[data-summary]"), errorBox(err));
    }
  }

  function edit(p = {}) {
    mount(dialog, html`<form autocomplete="off">
      <h2 id="portal-title">${p.id ? "Edit Portal" : "Add Portal"}</h2>${notice}
      <label>Name<input name="name" required maxlength="200" value="${p.name}"></label>
      ${selectField("category", "Category", { "": "Choose a category", ...categories }, p.category)}
      ${selectField("status", "Status", statuses, p.status || "pending")}
      ${Object.entries(fields).filter(([k]) => k !== "notes").map(([key, label]) =>
        html`<label>${label}<input name="${key}" value="${p[key]}"></label>`)}
      <label>Portal URL<input type="url" name="portal_url" value="${p.portal_url}"></label>
      <label>Notes<textarea name="notes" maxlength="4000">${p.notes}</textarea></label>
      <div role="alert"></div><div class="chips"><button class="btn primary">Save</button>
      <button type="button" class="btn ghost">Cancel</button></div></form>`);
    const form = dialog.querySelector("form");
    form.querySelector('[type="button"]').onclick = () => dialog.close();
    form.onsubmit = async event => {
      event.preventDefault();
      const body = Object.fromEntries(new FormData(form));
      const error = form.querySelector('[role="alert"]');
      if (!body.name.trim()) return void (error.textContent = "Enter a portal name.");
      if (body.portal_url && !safeLink(body.portal_url)) {
        error.textContent = "Use an HTTP or HTTPS link without credentials.";
        return;
      }
      const save = form.querySelector(".primary");
      save.disabled = true;
      try {
        if (p.id) await patch(`${endpoint}/${p.id}`, body);
        else await post(endpoint, body);
        dialog.close();
        await load();
      } catch (err) { error.textContent = err.message; }
      finally { save.disabled = false; }
    };
    dialog.showModal();
  }

  search.oninput = paint;
  root.onclick = async event => {
    const button = event.target.closest("button");
    if (!button) return;
    const { filter, edit: editId, delete: deleteId } = button.dataset;
    if (filter) {
      filters[filter] = button.value;
      button.parentElement.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String(b === button)));
      paint();
    } else if (button.hasAttribute("data-add")) edit();
    else if (editId) edit(items.find(p => p.id === Number(editId)));
    else if (deleteId) {
      const entry = items.find(p => p.id === Number(deleteId));
      if (!confirm(`Delete ${entry.name} from the portal registry?`)) return;
      try { await del(`${endpoint}/${entry.id}`); await load(); }
      catch (err) { alert.textContent = err.message; }
    }
  };
  await load();
}
