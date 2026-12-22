import { html, mount } from "../ui.js";

// Only the selected sub-tab's module is loaded, so the radar (#/expiring) keeps
// its old offline dependencies and does not need recompetes.js or awardintel.js.
export async function render(el, route) {
  const tab = route.name === "recompetes" ? "watch" : route.name === "buyers" ? "buyers" : "expiring";
  const current = html`aria-current="page"`;
  mount(el, html`
    <nav class="tabs" aria-label="Re-Competes">
      <a href="#/expiring" ${tab === "expiring" && current}>Expiring contracts</a>
      <a href="#/recompetes" ${tab === "watch" && current}>Recompete watch</a>
      <a href="#/buyers" ${tab === "buyers" && current}>Buying offices</a>
    </nav>
    <div data-panel></div>`);
  const mod = await import(tab === "watch" ? "./recompetes.js" : tab === "buyers" ? "./buyers.js" : "./expiring.js");
  if (route.isCurrent && !route.isCurrent()) return;
  return mod.render(el.querySelector("[data-panel]"), route);
}
