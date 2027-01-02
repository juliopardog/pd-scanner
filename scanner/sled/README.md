# Public state listings

Run `python -m scanner scan-sled` to scan all four public results pages.
Use `--state nc`, `--state fl`, `--state pa`, or `--state va` for one state.

| Command | Board source | Email portal |
| --- | --- | --- |
| `scan-nc-evp` | nc_evp | nc_evp |
| `scan-fl-vip` | fl_vip | fl_mfmp |
| `scan-pa-emarketplace` | pa_emarketplace | pa_emarketplace |
| `scan-va-eva` | va_eva | va_eva |

Each scan reads the initial public results page. For North Carolina it also
pages through the results (see below). It does not sign in, submit forms, or
fetch linked bid documents. For pages that
load listings through JavaScript (North Carolina does), the scan falls back to a
headless browser with a temporary profile and the normal browser sandbox. A blocked page, missing results, or unsupported layout counts
as a failure. Check the per-state status even when the combined command
succeeds. The command exits with code 1 if all selected states fail.

## North Carolina's pages

The state shows 10 listings a page, and only a click on its page links loads the
next one. After reading page 1, the scan opens the page again in the same kind of
browser and clicks through the rest (`browser.py`, over the browser's DevTools
port on 127.0.0.1). It stops at the last page, when a page repeats the one
before, after 30 pages, or after 2 minutes, and keeps the first of any repeated
solicitation number. If paging breaks, the scan uses page 1 alone and logs a
warning; the run still counts as ok, so a `fetched` count of 10 is the sign.

## The browser for North Carolina

The worker image includes Debian's `chromium-headless-shell`. The plain
`chromium` package and Google Chrome are not a substitute: their current
versions hang on `--dump-dom`, the option the scan uses to read the page. For
North Carolina the scan looks for `chromium-headless-shell`, then `chromium`,
then `google-chrome`. The other states look only for the last two, which are
not in the worker image, so adding this browser does not change them.

- **Worker only.** `docker-compose.yml` builds the worker with
  `INSTALL_NC_BROWSER=1`. The default is 0, so the API image has no browser.
  The browser adds about 540 MB.
- **Sandbox.** Docker's default seccomp profile (its list of allowed system
  calls) stops the browser from starting its own sandbox, and it exits with "No
  usable sandbox!". The worker uses `ops/chromium-seccomp.json` instead: Docker's
  default plus `clone` and `unshare`. Don't use `--no-sandbox`; the page comes
  from outside.
- **Running the scan by hand.** Use the worker container:
  `docker compose -p sam-scanner exec worker python -m scanner scan-sled --state nc`.
  The API container can't scan North Carolina. Outside Docker, install
  `chromium-headless-shell` on that machine. A browser installed only on the
  host is not available inside the container.

## Schedule and results

If Florida redirects to its service updates page, check the state's maintenance
notice. The scanner records a failed check and leaves existing bids alone.

The worker scans all four states once each weekday at `SCANNER_SLED_HOUR`
(default 8, in `SCANNER_TZ`). Set `SCANNER_SLED_ENABLED=0` to stop it. It reads
`sled_sync_runs` to see if today's run already happened, so a restart does not
run it twice. If every state fails, it tries up to three times that day.
`GET /system` has a `sled` section with the last run for each state, the next
run, the open count, and a problem line when a state fails or the scan is stale.

Run counts are saved in `sled_sync_runs`. Existing leads retain their original
source and any nonempty fields. The first saved listing snapshot is in
`opportunities.raw_json`. Treat its labeled fields as untrusted agency text.
