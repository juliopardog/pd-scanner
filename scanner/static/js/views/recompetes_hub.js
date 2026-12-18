import { html, mount } from "../ui.js";

// Only the selected sub-tab's module is loaded, so the radar (#/expiring) keeps
// its old offline dependencies and does not need recompetes.js or awardintel.js.
export async function render(el, route) {
  const watch = route.name === "recompetes";
  const current = html`aria-current="page"`;
  mount(el, html`
    <nav class="tabs" aria-label="Re-Competes">
      <a href="#/expiring" ${!watch && current}>Expiring contracts</a>
      <a href="#/recompetes" ${watch && current}>Recompete watch</a>
    </nav>
    <div data-panel></div>`);
  const mod = await import(watch ? "./recompetes.js" : "./expiring.js");
  if (route.isCurrent && !route.isCurrent()) return;
  return mod.render(el.querySelector("[data-panel]"), route);
}
