import { del, get, patch, post, put } from "../api.js";
import { ago, empty, errorBox, fmtWhen, html, mount, skeleton, toast, untilText } from "../ui.js";

const SA_NAME = { SDVOSBC: "SDVOSB set-aside", SDVOSBS: "SDVOSB sole source", VSA: "VA veteran-owned set-aside",
  VSS: "VA veteran-owned sole source", SBA: "Total small business", SBP: "Partial small business" };

const tags = (obj, neg = false) => html`<div class="tagcloud">${Object.entries(obj || {}).map(([k, v]) =>
  html`<span class="tag ${neg ? "neg" : ""}">${k}<b>${neg ? "−" : "+"}${v}</b></span>`)}</div>`;

const mb = (n) => (n ? `${(n / 1e6).toFixed(n < 1e7 ? 1 : 0)} MB` : "");
const OFFSITE = { s3: "copied to S3", none: "this laptop only (S3 not set up)", failed: "S3 upload FAILED" };

function backupLine(b) {
  if (!b || !b.last) return html`<span class="warn">Not set up</span> · see “Backups” in the README`;
  const ok = b.last_ok, last = b.last;
  if (last.status !== "ok") return html`<span class="warn">Last backup failed ${ago(last.started_at)}</span>${last.stats.error ? ` · ${last.stats.error}` : ""}${ok ? ` · last good one ${ago(ok.started_at)}` : ""}`;
  const off = last.stats.offsite || "none";
  return html`<span class="${off === "s3" ? "ok" : "warn"}">${ago(last.started_at)}</span> · ${mb(last.stats.size_bytes)} · ${OFFSITE[off] || off}`;
}

function restoreLine(b) {
  const r = b && b.last_restore_test;
  if (!r) return "Not run yet (runs on the 1st of each month)";
  return r.status === "ok" ? html`<span class="ok">Passed</span> ${ago(r.started_at)}` : html`<span class="warn">Failed</span> ${ago(r.started_at)} · ${r.stats.error || ""}`;
}

/** Which commit the laptop runs (ops/stamp-build.sh before each deploy). */
function buildLine(b) {
  if (!b || !b.url) return html`<span class="warn">Unknown</span> · run <code>ops/stamp-build.sh</code> in your git clone before copying files over`;
  const when = b.committed_at ? ` · committed ${ago(b.committed_at)}` : "";
  return html`<a href="${b.url}" target="_blank" rel="noopener"><code>${b.short}</code></a>${b.branch ? ` on ${b.branch}` : ""}${when}${b.dirty ? html` · <span class="warn">with uncommitted changes</span>` : ""}`;
}

const yes = (b) => (b ? html`<span class="ok">Yes</span>` : html`<span class="warn">No</span>`);

export async function render(el, { ctx, isCurrent }) {
  mount(el, skeleton(3));
  let s;
  try { s = await ctx.settings(); } catch (err) { if (isCurrent()) mount(el, errorBox(err)); return; }
  if (!isCurrent()) return;
  const p = s.profile, sys = s.system, th = p.thresholds || {};
  const sysNow = ctx.state.system || {};

  mount(el, html`
    <div class="page-head"><div><div class="label primary">06 / Settings</div><h1>Settings</h1></div>
      <p class="small muted" style="margin:0;max-width:460px">Read-only. Rules live in <code>${s.profile_file}</code>; secrets and schedule in <code>.env</code> on the laptop (<code>~/sam-scanner</code>).</p></div>

    <div class="grid-2">
      <div class="stack" style="gap:24px">
        <section class="card"><h2>${p.name}</h2>
          <dl class="kv" style="margin-top:12px"><dt>UEI</dt><dd class="tabular">${p.uei || "—"}</dd><dt>CAGE</dt><dd class="tabular">${p.cage || "—"}</dd>
            <dt>Profile id</dt><dd>${p.id}</dd></dl></section>

        <section class="card"><h2>What counts as a match</h2>
          <dl class="kv" style="margin-top:12px">
            <dt>Interested</dt><dd>score ${th.interested}+</dd>
            <dt>Maybe</dt><dd>score ${th.maybe}–${th.interested - 1}</dd>
            <dt>Instant email</dt><dd>score ${th.instant_alert}+</dd>
            <dt>Minimum relevance</dt><dd>${p.min_relevance} points from NAICS / PSC / keywords</dd>
            <dt>Too-close deadline</dt><dd>fewer than ${p.min_days_to_respond} days → rejected; fewer than ${p.tight_deadline_days} → −10</dd>
          </dl>
          <div class="label" style="margin-top:16px">Set-asides kept (others rejected)</div>
          <div class="tagcloud" style="margin-top:6px">${Object.entries(p.set_asides || {}).map(([k, v]) => html`<span class="tag" title="${SA_NAME[k] || k}">${k}<b>+${v}</b></span>`)}</div>
          <div class="label" style="margin-top:14px">Target states</div>
          <div style="margin-top:6px">${tags(p.geography?.states)}</div>
          <div class="label" style="margin-top:14px">Notice types</div>
          <div style="margin-top:6px">${tags(p.notice_types)}</div>
        </section>

        ${Object.entries(p.tracks || {}).map(([id, t]) => html`<section class="card">
          <div class="section-head"><h2>${t.label || id}</h2><span class="label">${t.remote_ok ? "remote OK" : "must be in a target state"}</span></div>
          <div class="label">NAICS</div><div style="margin:6px 0 12px">${tags(t.naics)}</div>
          <div class="label">PSC prefixes</div><div style="margin:6px 0 12px">${tags(t.psc_prefixes)}</div>
          <div class="label">Keywords (title counts double)</div><div style="margin:6px 0 12px">${tags(t.keywords)}</div>
          <div class="label">Negative keywords</div><div style="margin-top:6px">${tags(t.negative_keywords, true)}</div>
        </section>`)}
      </div>

      <div class="stack" style="gap:24px">
        <section class="card"><h2>Schedule</h2>
          <dl class="kv" style="margin-top:12px">
            <dt>Scans</dt><dd>every ${sys.interval_hours} hours${sysNow.next_cycle_at ? ` · next ${untilText(sysNow.next_cycle_at)}` : ""}</dd>
            <dt>Morning digest</dt><dd>${sys.digest_hour}:00 ${sys.timezone.replace("America/New_York", "Eastern")}</dd>
            <dt>Public address</dt><dd>${sys.public_url}</dd>
            <dt>API docs public</dt><dd>${sys.docs_public ? "Yes" : "No (only when started with --docs)"}</dd>
          </dl></section>

        <section class="card"><h2>Alerts</h2>
          <dl class="kv" style="margin-top:12px">
            <dt>Email alerts</dt><dd>${yes(sys.email.enabled)} · mail server set up: ${yes(sys.email.smtp_configured)}</dd>
            <dt>Recipients</dt><dd>${sys.email.recipients.join(", ") || "none"}</dd>
            <dt>Daily digest</dt><dd>${yes(sys.email.daily_digest)}</dd>
            <dt>Bot webhook</dt><dd>${yes(sys.webhook.enabled && sys.webhook.configured)} · score ${sys.webhook.min_score}+ · signed: ${yes(sys.webhook.signed)}</dd>
            <dt>Bots with access</dt><dd>${sys.bots.join(", ") || "none"}</dd>
          </dl></section>

        <section class="card"><h2>SAM.gov</h2>
          <dl class="kv" style="margin-top:12px">
            <dt>Daily file</dt><dd>Every notice, refreshed by SAM.gov around 11:30 PM Eastern. Downloaded only when it changes.</dd>
            <dt>Same-day API</dt><dd>${sys.sam_api.key_configured ? html`${sys.sam_api.daily_calls} calls/day, spaced out · used today: ${sys.sam_api.budget.used}/${sys.sam_api.budget.limit}` : "off (no API key)"}</dd>
          </dl></section>

        <section class="card"><h2>Monitoring &amp; backups</h2>
          <dl class="kv" style="margin-top:12px">
            <dt>Outside watchdog</dt><dd>${sysNow.heartbeat_configured ? html`<span class="ok">On</span> · emails you if scans stop, even if the laptop is off` : html`<span class="warn">Off</span> · set <code>SCANNER_HEARTBEAT_URL</code>`}</dd>
            <dt>Health checks</dt><dd>${(sysNow.health_events || []).length ? html`<span class="warn">${sysNow.health_events.length} open</span> · ${sysNow.health_events.map((e) => e.title).join(", ")}` : html`<span class="ok">All passing</span>`}</dd>
            <dt>Running commit</dt><dd>${buildLine(sys.build)}</dd>
            <dt>Last backup</dt><dd>${backupLine(sysNow.backup)}</dd>
            <dt>Restore test</dt><dd>${restoreLine(sysNow.backup)}</dd>
          </dl></section>

        <section class="card"><h2>How to change things</h2>
          <ul class="reasons" style="gap:8px">
            <li><span class="pts">1</span><span><strong>Scoring rules</strong> (states, set-asides, thresholds, keywords): edit <code>${s.profile_file}</code> in <code>~/sam-scanner</code> on the laptop. The next scan rescores everything.</span></li>
            <li><span class="pts">2</span><span><strong>Email recipients, webhook score</strong>: the <code>notify:</code> section of the same file.</span></li>
            <li><span class="pts">3</span><span><strong>Schedule, mail password, bot tokens, SAM key</strong>: <code>~/sam-scanner/.env</code>, then <code>docker compose -p sam-scanner up -d</code>.</span></li>
            <li><span class="pts">4</span><span><strong>Dashboard password</strong>: on the laptop run <code>cd ~/sam-scanner && python3 -m scanner.auth --write-env .env</code>, then <code>docker compose -p sam-scanner up -d --force-recreate api</code>. Everyone is signed out.</span></li>
          </ul></section>

        <section class="card"><h2>Deadlines calendar</h2>
          <div class="small" style="margin-top:8px" data-calendar>Loading…</div></section>

        <section class="card" id="team-card" hidden><h2>Team</h2><div data-team>Loading…</div></section>

        <section class="card" id="send-card"><h2>Sending email</h2><div data-sendsw>Loading…</div></section>

        <section class="card"><h2>Install on your phone</h2>
          <p class="small" style="margin:8px 0 0"><strong>iPhone:</strong> open this page in Safari → Share → <em>Add to Home Screen</em>. <strong>Android:</strong> Chrome menu → <em>Install app</em>. <strong>Desktop:</strong> the install icon in Chrome/Edge's address bar.</p>
        </section>
        ${sys.session_secret_set ? "" : empty("Session secret not set.", "Sign-ins reset when the api restarts. Add SCANNER_SESSION_SECRET to .env.")}
      </div>
    </div>`);

  teamCard(el.querySelector("#team-card"), isCurrent);
  sendCard(el.querySelector("#send-card"), isCurrent);
  const box = el.querySelector("[data-calendar]");
  try {
    const cal = await get("/calendar/link");
    if (!isCurrent() || !box) return;
    mount(box, cal.url
      ? html`Due dates, Q&amp;A cutoffs and site visits for notices marked ${cal.labels.join(" or ")}.
          In Google Calendar: <em>Other calendars → + → From URL</em>, then paste this address. Keep it private: it is the key.
          <input class="input" readonly value="${cal.url}" data-cal-url style="width:100%;margin-top:8px">
          <div class="muted" style="margin-top:6px">Google refreshes it every few hours, so the scanner's own alerts stay the fast warning.</div>`
      : html`Off. On the laptop run <code>python -m scanner calendar-token</code>, add the line to <code>.env</code>, restart the api, and the address shows here.`);
    box.querySelector("[data-cal-url]")?.addEventListener("focus", (e) => e.target.select());
  } catch { if (box) mount(box, html`<span class="muted">Not available on this server yet.</span>`); }
}


// ---- Team profiles (Dec 26): Julio's own IAM. Only Julio (root) changes them. ----
const ROLE_HELP = { viewer: "reads only", member: "works like the bots: changes go to you as proposals",
  admin: "everything you can do on contracts, but not this list" };

function teamRow(p, canEdit) {
  const state = p.removed ? "removed" : p.active ? "on" : "off";
  return html`<li class="needs-item" data-user="${p.username}">
    <div class="row" style="gap:8px;flex-wrap:wrap;justify-content:space-between">
      <strong>${p.display_name}</strong>
      <span class="small muted">${p.username}${p.email ? ` · ${p.email}` : ""}</span></div>
    <div class="small">${p.role}: ${ROLE_HELP[p.role] || ""} · ${state}
      · ${p.password_set ? (p.last_login_at ? `last signed in ${fmtWhen(p.last_login_at)}` : "never signed in") : "no password yet"}</div>
    ${canEdit && !p.removed ? html`<div class="needs-actions">
      <select class="input" data-role aria-label="Role for ${p.username}" style="max-width:140px">
        ${["viewer", "member", "admin"].map((r) => html`<option value="${r}" ${r === p.role ? "selected" : ""}>${r}</option>`)}</select>
      <button class="btn sm" data-toggle>${p.active ? "Turn off" : "Turn on"}</button>
      <button class="btn ghost sm" data-remove>Remove</button></div>` : ""}
  </li>`;
}

async function teamCard(card, isCurrent) {
  if (!card) return;
  let me, team;
  try { me = await get("/auth/me"); team = await get("/team"); } catch { return; }   // bots and members: no card
  if (!isCurrent()) return;
  card.hidden = false;
  const box = card.querySelector("[data-team]");
  const canEdit = !!me.manages_team;
  const draw = (t) => mount(box, html`
    <p class="small muted" style="margin:6px 0 10px">You (${t.root}) are the root account: no profile can change or remove you.
      Every change anyone makes is logged under their own name. New profiles start as viewers.</p>
    ${t.items.length ? html`<ul class="stack" style="list-style:none;padding:0;margin:0">${t.items.map((p) => teamRow(p, canEdit))}</ul>`
      : html`<p class="small muted">No profiles yet.</p>`}
    ${canEdit ? html`<form class="stack" data-new style="margin-top:14px;gap:8px">
      <div class="label">Add a person</div>
      <input class="input" name="username" placeholder="username (e.g. first name)" required maxlength="32">
      <input class="input" name="display_name" placeholder="Full name" required maxlength="120">
      <input class="input" name="email" type="email" placeholder="their @pardodigital.com address" maxlength="254">
      <select class="input" name="role">${["viewer", "member", "admin"].map((r) => html`<option value="${r}">${r}: ${ROLE_HELP[r]}</option>`)}</select>
      <button class="btn primary" type="submit">Add profile</button>
      <p class="small muted" style="margin:0">They can sign in once you set their password on the laptop:
        <code>python -m scanner team set-password USERNAME</code></p></form>` : ""}`);
  draw(team);
  if (!canEdit) return;
  const reload = async () => { team = await get("/team"); if (isCurrent()) draw(team); };
  box.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = e.target;
    try {
      await post("/team", { username: f.username.value.trim(), display_name: f.display_name.value.trim(),
        email: f.email.value.trim() || null, role: f.role.value });
      toast("Profile added. Set its password on the laptop next.");
      await reload();
    } catch (err) { toast(err.message, { error: true }); }
  });
  box.addEventListener("change", async (e) => {
    const sel = e.target.closest("[data-role]");
    if (!sel) return;
    const user = sel.closest("[data-user]").dataset.user;
    try { await patch(`/team/${encodeURIComponent(user)}`, { role: sel.value }); toast(`${user} is now ${sel.value}.`); await reload(); }
    catch (err) { toast(err.message, { error: true }); await reload(); }
  });
  box.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-toggle], [data-remove]");
    if (!b) return;
    const row = b.closest("[data-user]"), user = row.dataset.user;
    const p = team.items.find((x) => x.username === user);
    try {
      if (b.hasAttribute("data-remove")) {
        if (!confirm(`Remove ${user}? They can't sign in again. Their log lines stay.`)) return;
        await post(`/team/${encodeURIComponent(user)}/remove`, {});
        toast(`Removed ${user}.`);
      } else {
        await patch(`/team/${encodeURIComponent(user)}`, { active: !p.active });
        toast(`${user} is ${p.active ? "off" : "on"}.`);
      }
      await reload();
    } catch (err) { toast(err.message, { error: true }); }
  });
}


// ---- Sending email (Dec 30): Julio's switch and the stop list. Only his own login turns sending on. ----
const SEND_MODE = { off: "Off on this server (SCANNER_SEND_MODE=off). Nothing is approved or sent.",
  dry_run: "Dry run: approvals and every check run, nothing is sent, and the 4 AM drop keeps going.",
  live: "Live: an approved email is sent from julio@pardodigital.com while the switch below is on." };

async function sendCard(card, isCurrent) {
  const box = card && card.querySelector("[data-sendsw]");
  if (!box) return;
  async function draw() {
    let sw, stop;
    try { [sw, stop] = await Promise.all([get("/send/switch"), get("/send/stop-list")]); }
    catch { if (isCurrent()) mount(box, html`<span class="muted">Not available on this server yet.</span>`); return; }
    if (!isCurrent()) return;
    mount(box, html`<p class="small" style="margin:8px 0">${SEND_MODE[sw.mode] || sw.mode}</p>
      <div class="row" style="gap:8px;align-items:center;flex-wrap:wrap">
        <span class="badge ${sw.on ? "okb" : ""}">${sw.on ? "Switch on" : "Switch off"}</span>
        <button class="btn sm ${sw.on ? "" : "primary"}" type="button" data-flip="${sw.on ? "off" : "on"}">${sw.on ? "Turn sending off" : "Turn sending on"}</button>
        ${sw.set_by ? html`<span class="small muted">${sw.set_by} · ${fmtWhen(sw.set_at)}</span>` : ""}</div>
      <p class="small muted" style="margin:8px 0">Only you approve an email, or Geoffrey when you tell him to in chat. Bots can send small replies on their own (a thank-you, a receipt, a fact on file, a question to the contracting officer) when every rule allows it; you get the exact text of each in a daily email and on the Brief. Only you change this switch.</p>
      <h3 class="small" style="margin:12px 0 4px">Never email</h3>
      ${stop.items.length ? html`<ul class="small">${stop.items.map((i) => html`<li data-stop="${i.id}">${i.entry}${i.reason ? html` <span class="muted">· ${i.reason}</span>` : ""}
          <span class="muted">· ${i.added_by}</span> <button class="btn ghost sm" type="button" data-unstop>Take off</button></li>`)}</ul>`
        : html`<p class="small muted" style="margin:0">Nobody yet.</p>`}
      <form class="row" style="gap:6px;margin-top:8px" data-addstop>
        <input class="input" name="entry" maxlength="320" placeholder="name@agency.gov or @agency.gov" aria-label="Address or domain to never email">
        <button class="btn sm" type="submit">Add</button></form>`);
  }
  box.addEventListener("click", async (e) => {
    try {
      const flip = e.target.closest("[data-flip]");
      if (flip) {
        const on = flip.dataset.flip === "on";
        await put("/send/switch", { on });
        toast(on ? "Sending is on." : "Sending is off. Approved emails wait.");
      } else if (e.target.closest("[data-unstop]")) {
        await del(`/send/stop-list/${e.target.closest("[data-stop]").dataset.stop}`);
      } else return;
    } catch (err) { toast(err.message, { error: true }); }
    await draw();
  });
  box.addEventListener("submit", async (e) => {
    e.preventDefault();
    const entry = e.target.querySelector("[name=entry]").value.trim();
    if (!entry) return;
    try { await post("/send/stop-list", { entry }); } catch (err) { toast(err.message, { error: true }); }
    await draw();
  });
  await draw();
}
