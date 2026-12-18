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

Run counts are saved in `sled_sync_runs`. Existing leads retain their original
source and any nonempty fields. The first saved listing snapshot is in
`opportunities.raw_json`. Treat its labeled fields as untrusted agency text.
