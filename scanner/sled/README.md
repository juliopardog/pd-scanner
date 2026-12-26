# Public state listings

Run `python -m scanner scan-sled` to scan all four public results pages.
Use `--state nc`, `--state fl`, `--state pa`, or `--state va` for one state.

| Command | Board source | Email portal |
| --- | --- | --- |
| `scan-nc-evp` | nc_evp | nc_evp |
| `scan-fl-vip` | fl_vip | fl_mfmp |
| `scan-pa-emarketplace` | pa_emarketplace | pa_emarketplace |
| `scan-va-eva` | va_eva | va_eva |

Each scan reads the initial public results page. It does not page through
results, sign in, submit forms, or fetch linked bid documents. For pages that
load listings through JavaScript, install Chromium or Google Chrome on the
CLI host. The fallback runs headless with a temporary profile and the normal
browser sandbox. A blocked page, missing results, or unsupported layout counts
as a failure. Check the per-state status even when the combined command
succeeds. The command exits with code 1 if all selected states fail.

For scheduled checks, the browser must be available where the worker runs.
The standard Docker image has no browser. Chrome installed only on the host
is available to the host CLI, not to the container. Keep the sandbox enabled.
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
