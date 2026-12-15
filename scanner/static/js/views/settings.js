import { get } from "../api.js";
import { ago, empty, errorBox, html, mount, skeleton, untilText } from "../ui.js";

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

        <section class="card"><h2>Install on your phone</h2>
          <p class="small" style="margin:8px 0 0"><strong>iPhone:</strong> open this page in Safari → Share → <em>Add to Home Screen</em>. <strong>Android:</strong> Chrome menu → <em>Install app</em>. <strong>Desktop:</strong> the install icon in Chrome/Edge's address bar.</p>
        </section>
        ${sys.session_secret_set ? "" : empty("Session secret not set.", "Sign-ins reset when the api restarts. Add SCANNER_SESSION_SECRET to .env.")}
      </div>
    </div>`);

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
