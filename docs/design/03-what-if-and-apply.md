# Design: "what if" backtests + one-click apply for profile changes

Status: proposed · Scope: medium (≈4–6 days) · Depends on: `check-profile` validator from design #1

## Why

The scanner already collects everything needed to learn: your labels (`feedback`), bot rule
proposals (`proposals`, as `{"dotted.path": value}`), and a Tuning tab listing misses and false
alarms. But the loop is open:

1. A bot proposes "`tracks.cloud_it.keywords.sharepoint: 8`".
2. You accept it — **blind**: nothing tells you what it would change.
3. You copy YAML by hand into `config/profiles/pardo-digital.yaml`, on the laptop, over SSH.
4. You find out over the next week whether it helped.

This design adds **(a) a backtest** that answers "what would this change have done to the last N days
of notices, and does it agree better with my labels?", and **(b) an apply step** that writes the change
safely, keeps every revision, and can roll back.

---

## User experience

**Bots → Proposals card** (today: summary, YAML, Accept/Reject) gains an impact panel, computed
automatically when the proposal is created:

```
sharepoint: 8 → cloud_it keywords                       by grok-analyst · 2h ago
Impact over the last 90 days (3,412 notices you could have bid on)
  ✅ +3 of your labels now caught      (2 Interested, 1 Bid that the rules had missed)
  ⚠️ +1 false alarm                    (1 you marked Not interested now scores Interested)
  📈 +6 new matches, 0 dropped       → about +0.5 alerts/week
  Agreement with your labels: 71% → 76%
  [See the 7 notices that move]  [Accept & apply]  [Accept, don't apply]  [Reject]
```

"See the notices that move" opens a list: title, old → new score/bucket, your label if any, and the
**reasons diff** (`+8 'sharepoint' in description`) — the same `reasons` strings scoring already writes.

**Settings** becomes editable for the tunable parts (keywords, negative keywords, NAICS/PSC points,
states, thresholds, Jev gates). Edits build the same `change` dict a bot would send, so they go through
the identical path: **Preview impact → Apply**. Free-form YAML editing is intentionally not offered in the
app (comments and structure matter, and the shell/git path still exists).

**Settings → History**: every revision with who/when/why, the diff, its backtest at the time, and **Roll back**.

---

## Part A — Backtest engine (`scanner/backtest.py`)

### Core idea
`scoring.score_notice(opp, profile, now, doc_text, jev)` is already a pure function. A backtest scores a
sample of stored notices **twice — with the current profile and with the candidate — in memory, using the
same inputs for both**, then compares. Nothing is written to `scores`.

Comparing candidate vs **re-computed baseline** (not vs the stored `scores` table) is essential:
stored scores were computed at different times, with different `now`, before/after attachments were
read, and before Jev answered. Only a same-inputs A/B isolates the effect of the rule change.

### Inputs
- **Window**: notices with `first_seen_at` in the last `days` (default 90, max 365).
- **`now` per notice = its `first_seen_at`.** Otherwise every past notice fails `deadline_passed` and the
  backtest is meaningless. This answers "when it appeared, would we have flagged it?" — which is what alerts are about.
- Description, attachment text (`document_text`), and latest Jev answers — the same lookups `score_all` uses.
  Caveat (shown in the UI): attachment text is deleted 30 days after a deadline, so older notices are
  scored on description only, *identically in both arms*, so the comparison stays fair but document-driven
  rules are under-measured for old notices.
- **Duplicates**: apply the same "newest per solicitation number" collapse as `score_all`
  (extract it into a helper both call) so the counts match what you'd actually have seen.
- **Pre-filter for speed**: notices rejected by profile-independent rules in *both* arms
  (wrong set-aside, award notice type) are skipped — unless the change touches `set_asides` or `notice_types`.

### Labels → ground truth
Latest label per notice (same subquery as `/tuning`):

| Label | Treated as | Notes |
|---|---|---|
| `interested`, `bid`, `won`, `lost` | **positive** (should be ≥ maybe) | matches `/tuning` today |
| `not_interested` | **negative** (should not be Interested) | |
| `no_bid` | **excluded** by default | often "good fit, no capacity" — not a scoring error. Toggle in the UI |

Bot labels count, but are reported separately ("your labels" vs "incl. bots") — a bot agreeing with the rules
it proposed shouldn't grade its own homework.

### Outputs (stored, so they're shown instantly and kept for history)
```jsonc
{
  "window_days": 90, "notices": 3412, "labeled": 58,
  "baseline":  {"interested": 41, "maybe": 77, "alerts": 19, "agreement": 0.71, "caught": 30, "false_alarms": 4},
  "candidate": {"interested": 45, "maybe": 79, "alerts": 25, "agreement": 0.76, "caught": 33, "false_alarms": 5},
  "alerts_per_week": {"baseline": 1.5, "candidate": 2.0},
  "movers": [ {"notice_id": "...", "title": "...", "label": "interested",
               "from": {"score": 31, "bucket": "not_useful", "rejected_by": "not_relevant"},
               "to":   {"score": 47, "bucket": "maybe"},
               "reasons_added": ["+8 'sharepoint' in description"], "reasons_removed": []} ],
  "warnings": ["11 notices scored without attachment text (older than retention)"],
  "elapsed_ms": 8400
}
```
- **caught** = positives in maybe/interested · **false_alarms** = negatives in interested ·
  **agreement** = (caught + negatives correctly outside interested) / labeled.
- Movers sorted: labeled first, then by size of score change; capped at 200 in storage.

### Storage: `backtests` table
`id, profile_id, change (JSON), proposal_id (nullable), base_profile_hash, window_days, status (queued|running|done|failed), result (JSON), requested_by, created_at, finished_at`.
`base_profile_hash` lets the UI mark a result **stale** when the live profile changed since it ran.

### Running it
- Runs in the **worker** (not the API process): the API inserts a `queued` row and returns its id;
  the scheduler loop (already ticking every 5 min) gets a short-tick check (every 15 s) for queued backtests.
  The UI polls `GET /backtests/{id}`. Keeps heavy CPU out of request handling on a laptop.
- **Auto-run** when a proposal is created, so the impact is ready when you open the Bots screen.
- Performance estimate: ~3–5k notices × 2 arms × ~150 keyword regexes (already `lru_cache`d) is
  ~5–15 s in CPython. If that's too slow: score only the track(s) the change touches and reuse the
  baseline arm across backtests with the same `base_profile_hash` (cache baseline results keyed by hash+window).

### API
| Endpoint | Who | Purpose |
|---|---|---|
| `POST /backtests` `{profile_id, change, days}` | bots + you | Queue a what-if for any change |
| `GET /backtests/{id}` | bots + you | Status + result |
| `GET /proposals` | — | each proposal now includes `backtest` (latest result, with `stale` flag) |

Bots get this too, which changes their behaviour for the better: a bot can test a hypothesis before
proposing it, and `docs/BOT_INSTRUCTIONS.md` should say "only propose changes whose backtest doesn't add false alarms".

---

## Part B — Apply, revisions, rollback

### The hard constraints found in the current setup
1. **The profile is mounted read-only** (`./config:/app/config:ro`) in both containers.
2. **The YAML is the documentation** — heavy comments explain every number (calibration dates, why 811210 is
   noisy). `yaml.safe_dump` would delete all of them.
3. `profile_hash` changes on any edit, so the next `score_all` rescans everything — and a looser profile can
   push many old notices over `instant_alert` **at once → alert storm**.
4. API and worker are separate processes; both call `load_profiles()` fresh, so no restart is needed, but
   two writers must not race.

### Design
- **Comment-preserving edit**: add `ruamel.yaml` and apply the dotted-path `change` with its round-trip
  loader. New keys are inserted next to their siblings; comments and ordering survive. A value of `null`
  means "remove this key" (needed for "drop keyword X").
- **Validate before writing**: run design #1's `check-profile` on the result in memory. Refuse with the error
  if it fails.
- **Write path**: only the **API** writes. Mount `./config/profiles` read-write for `api` only (worker stays
  `:ro`). Write to `pardo-digital.yaml.tmp`, `fsync`, `os.replace` → atomic; a reader never sees half a file.
- **Optimistic concurrency**: apply requests carry the `base_profile_hash` they were previewed against; if the
  file changed since (you edited it by hand over SSH), return `409` "profile changed since this preview — re-run".
- **`profile_revisions` table**: `id, profile_id, hash, content (full YAML text), change, reason, proposal_id,
  backtest_id, author, created_at`. Every apply stores the **new full text**; on first use, the current file is
  stored as revision 0. Rollback = apply revision N's content (itself a new revision — history is append-only).
  This is in the database, so design #1's backups cover it.
- **Git** (optional, host side): the container shouldn't hold git credentials. A tiny host cron
  (`ops/commit-profile.sh`, every 10 min) commits `config/profiles/` if changed, using the latest revision's
  `reason` as the message. You still get `git log` on the laptop; pushing to GitHub stays your call.

### After apply: rescore without an alert storm
- The API sets a `rescore_requested` flag (row in `runs`, `job='rescore_request'`); the worker picks it up
  within 15 s and runs `score_all` (it would happen anyway at the next cycle; this just makes the result visible now).
- **Alert policy for notices that newly qualify because of a profile change** (default: *quiet*):
  they appear in the app and in tomorrow's digest under "New because of your rule change on Nov 27",
  but don't send instant email/webhook. Implemented by recording a `notifications` row with
  `status='skipped', detail='profile change r12'` for each notice that crossed `instant_alert` in that rescore
  (the unique key already prevents a later duplicate). Notices that are **genuinely new or amended** still alert normally.
  Option on the Apply button: "Also alert on these N now" for when you *want* them pushed.

### API
| Endpoint | Who | Purpose |
|---|---|---|
| `POST /profiles/{id}/apply` `{change, base_profile_hash, reason, proposal_id?, backtest_id?, alert_new: false}` | **human only** (`Depends(human)`) | Validate → write → revision → rescore request |
| `GET /profiles/{id}/revisions` | anyone | History list with diffs |
| `POST /profiles/{id}/revisions/{rev}/rollback` | human only | Restore a revision (as a new revision) |
| `PATCH /proposals/{id}` | — | `status: "accepted"` gains `apply: true|false` |

Bots can propose and backtest; **only you can apply.** That boundary stays exactly where it is today.

### Safety rails
- Refuse to apply if the backtest is missing or stale (UI re-runs it automatically; API returns `409`).
- Confirmation text when the change **adds false alarms or drops a labeled positive**: "This drops *Fort Moore LVT
  replacement*, which you marked Bid."
- Changes to `thresholds`, `set_asides` and `jev.mode` show an extra "this affects every notice" warning.
- Guard against overfitting: with fewer than ~20 labels in the window, show agreement as "not enough labels to
  judge" instead of a percentage that swings on one notice.

---

## What this unlocks later
- **Weekly auto-tuning report**: the worker backtests each pending proposal and the top recurring misses every
  Sunday and emails "3 proposals would improve agreement; 1 would add alerts."
- **Threshold calibration**: sweep `interested` / `instant_alert` / Jev `promote_at` / `drop_below` through a
  range and plot agreement vs alerts/week — pick the knee instead of guessing.
- The same engine evaluates any future scoring signal (e.g. embeddings) before it goes live.

## Build order & effort

| Step | Effort |
|---|---|
| 1. Extract duplicate-collapse helper from `score_all`; `backtest.run(profile, change, days)` pure function + tests | 1 day |
| 2. `backtests` table, worker queue, `POST/GET /backtests`, auto-run on proposal | 0.5 day |
| 3. Proposal card impact panel + movers list | 1 day |
| 4. `ruamel.yaml` apply, validation, atomic write, `profile_revisions`, rollback endpoints + tests (comment preservation test on the real profile) | 1 day |
| 5. Rescore request + quiet alerts for rule-change matches + digest section | 0.5–1 day |
| 6. Editable Settings (structured forms → `change`) + History tab | 1–1.5 days |
| 7. compose change (`profiles` rw for api), host git cron, BOT_INSTRUCTIONS update | 0.5 day |

Steps 1–3 alone (backtest visible on proposals, apply still manual) is a useful first release: ≈2.5 days.

## Open questions
1. Default backtest window — 90 days, or all history?
2. Should `no_bid` count as negative, neutral (proposed), or depend on the note?
3. Rule-change matches: quiet by default (proposed), or alert?
4. Do you want the host-side git auto-commit, or is the in-app revision history enough?
