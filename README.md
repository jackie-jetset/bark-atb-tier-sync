# ATB tier sync

Daily Cloud Run job. It reads the `BigQuery: ATB E-commerce Upcoming Order` events from Klaviyo, works out each person's tiered-promo status, and writes it to their Klaviyo profile so campaign banners can use it.

## Profile properties it writes

| Property | Example | Notes |
|---|---|---|
| `ATB Promo Name` | Get Ready for the New Year | |
| `ATB Promo Add-On Subtotal` | 37.0 | Next Month ATNO subtotal |
| `ATB Promo Tier` | 2 | 0 = no add-ons, 1 = any add-on, 2 = $35+, 3 = $55+ |
| `ATB Promo Next Tier` | 3 | blank at tier 3 |

The email calculates the $ to the next tier from the subtotal, e.g. `{{ s|floatadd:-55|abs|floatformat:2 }}`.
| `ATB Promo Updated At` | 2026-12-10 | Show the personalized banner only when this is today's date |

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

## Deploy (jetset-customer-analytics)

```bash
gcloud run jobs deploy atb-tier-sync --source . --region us-central1 \
  --project jetset-customer-analytics \
  --set-secrets KLAVIYO_API_KEY=<bark-klaviyo-key-secret>:latest \
  --set-env-vars DRY_RUN=true

gcloud run jobs execute atb-tier-sync --region us-central1 --project jetset-customer-analytics

# Daily at 12:30 UTC (about 1 hour after the BigQuery sync)
gcloud scheduler jobs create http atb-tier-sync-daily --schedule "30 12 * * *" --time-zone UTC \
  --uri "https://run.googleapis.com/v2/projects/jetset-customer-analytics/locations/us-central1/jobs/atb-tier-sync:run" \
  --http-method POST --oauth-service-account-email <scheduler-sa>
```

## Tests

`pytest test_tiers.py`

## GitHub Actions

`.github/workflows/deploy-atb-tier-sync.yml` runs the tests, deploys the Cloud Run job, and creates or updates the daily Cloud Scheduler trigger. It runs on every push to `main` and can also be started by hand, with an optional "run now". GitHub signs in to Google Cloud with Workload Identity Federation, and the Klaviyo key stays in Secret Manager, so no secrets are stored in GitHub. The repo variables it needs are listed at the top of the workflow file.
