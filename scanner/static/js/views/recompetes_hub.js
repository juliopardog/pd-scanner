import { html, mount } from "../ui.js";
import { render as renderRadar } from "./expiring.js";
import { render as renderWatch } from "./recompetes.js";

export function render(el, route) {
  const watch = route.name === "recompetes";
  const current = html`aria-current="page"`;
  mount(el, html`
    <nav class="tabs" aria-label="Re-Competes">
      <a href="#/expiring" ${!watch && current}>Expiring contracts</a>
      <a href="#/recompetes" ${watch && current}>Recompete watch</a>
    </nav>
    <div data-panel></div>`);
  const renderPanel = watch ? renderWatch : renderRadar;
  return renderPanel(el.querySelector("[data-panel]"), route);
}
