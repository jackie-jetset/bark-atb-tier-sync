# ATB tier sync

Daily GitHub Actions job. It reads the `BigQuery: ATB E-commerce Upcoming Order` events from Klaviyo, works out each person's tiered-promo status, and writes it to their Klaviyo profile so campaign banners can use it.

## Profile properties it writes

| Property | Example | Notes |
|---|---|---|
| `ATB Promo Name` | Get Ready for the New Year | |
| `ATB Promo Add-On Subtotal` | 37.0 | Next Month ATNO subtotal |
| `ATB Promo Tier` | 2 | 0 = no add-ons, 1 = any add-on, 2 = $35+, 3 = $55+ |
| `ATB Promo Next Tier` | 3 | blank at tier 3 |

The email calculates the $ to the next tier from the subtotal, e.g. `{{ s|floatadd:-55|abs|floatformat:2 }}`.
| `ATB Promo Updated At` | 20261210 | Number (YYYYMMDD), so Klaviyo doesn't timezone-shift it. Show the personalized banner only when this is today |

## Config (env vars)

| Var | Default | |
|---|---|---|
| `KLAVIYO_API_KEY` | none | Fill from Secret Manager (`--set-secrets`). Needs events:read, profiles:write |
| `KLAVIYO_API_KEY_SECRET` | none | Alternative: full secret version path, fetched at runtime |
| `DRY_RUN` | `true` | Writes a CSV and sends nothing. Set `false` to go live |
| `WRITE_MODE` | `bulk` | `bulk` (import jobs of up to 10k) or `patch` (one call per profile, slower) |
| `TIER_FLOORS` | `0.01,35,55` | Change each month to match the promo |
| `PROMO_NAME` | Get Ready for the New Year | Change each month |
| `INCLUDE_SHIP_NOW` | `false` | Flip if Bark confirms Ship Now counts toward the threshold |
| `LOOKBACK_HOURS` | `24` | Event window |
| `METRIC_ID` / `SUBTOTAL_FIELD` / `PROP_PREFIX` / `KLAVIYO_REVISION` | see main.py | |

## How it runs

GitHub Actions (`.github/workflows/atb-tier-sync.yml`) runs it every day at 12:30 UTC, about an hour after the BigQuery -> Klaviyo sync. To run it by hand: **Actions -> ATB tier sync -> Run workflow** (dry run is ticked by default).

GitHub signs in to Google Cloud with Workload Identity Federation, and the script reads the Klaviyo key from Secret Manager (`klaviyo-api-key-bark-atb-tier-sync`) at runtime. No secrets are stored in GitHub. Dry-run CSVs are uploaded as a run artifact and kept for 3 days.

Repo variables: `GCP_WIF_PROVIDER`, `GCP_SA` (Secret Accessor on that one secret), `ATB_DRY_RUN`.

Klaviyo key scopes: Events = Read, Profiles = Full. Everything else = No Access.

Note: GitHub scheduled runs can start a few minutes late at busy times. That's fine here because sends go out later in the day.

## Rolling out safely (manual runs)

Go to **Actions → ATB tier sync → Run workflow**:

| Step | dry_run | mode | test_profile_id | test_subtotal | max_profiles |
|---|---|---|---|---|---|
| 1. Dry run on real batch | ✅ | sync | | | 0 |
| 2. One test profile | ☐ | sync | `<profile id>` | 43.98 | |
| 3. Small live batch | ☐ | sync | | | 100 |
| 4. Full run | ☐ | sync | | | 0 |
| Undo a batch | ☐ | cleanup | (same as the run) | | (same as the run) |

Scheduled runs ignore these options and do the full sync, which stays a dry run until the `ATB_DRY_RUN` variable is `false`.

## Tests

`pytest test_tiers.py`
