import { api, ApiError } from "../api.js";
import { html, mount } from "../ui.js";

export function render(root, { message, onDone }) {
  mount(root, html`
    <div class="login-wrap">
      <form class="login card" autocomplete="on">
        <div class="mark" aria-hidden="true">PD</div>
        <h1>Opportunity Command</h1>
        <p class="muted small" style="margin:0 0 18px">Pardo Digital LLC · federal opportunities, scored for you.</p>
        <input type="text" name="username" autocomplete="username" value="julio" hidden>
        <div class="field">
          <label class="label" for="pw">Password</label>
          <input class="input" id="pw" name="password" type="password" autocomplete="current-password" required autofocus>
        </div>
        <p class="err" id="err" role="alert">${message || ""}</p>
        <button class="btn primary" type="submit" style="width:100%">Sign in</button>
      </form>
    </div>`);
  const form = root.querySelector("form");
  const err = root.querySelector("#err");
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = form.querySelector("button");
    btn.disabled = true; err.textContent = "";
    try {
      await api("/auth/login", { method: "POST", body: { password: form.password.value }, cache: false });
      onDone();
    } catch (ex) {
      err.textContent = ex instanceof ApiError && ex.status === 0
        ? "Can't reach the scanner. Check your connection." : ex.message;
      btn.disabled = false;
      form.password.select();
    }
  });
}
