"""
ATB tiered promo -> Klaviyo profile properties.

Daily job (run after the BigQuery -> Klaviyo sync, ~11:20 UTC):
  1. Pull today's "BigQuery: ATB E-commerce Upcoming Order" events from Klaviyo.
  2. Keep the latest event per profile and read the add-on subtotal.
  3. Work out tier, next tier and $ to next tier.
  4. Write them to each profile (bulk import job, or per-profile PATCH as a fallback).

Config is all env vars (see README). The Klaviyo key is fetched from Secret
Manager at runtime via KLAVIYO_API_KEY_SECRET (how the GitHub Actions run works),
or taken from KLAVIYO_API_KEY for local testing. Never hard-code it.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterator

import requests

log = logging.getLogger("atb_tier_sync")

API = "https://a.klaviyo.com/api"
REVISION = os.getenv("KLAVIYO_REVISION", "2024-10-15")

METRIC_ID = os.getenv("METRIC_ID", "TqSac6")
SUBTOTAL_FIELD = os.getenv(
    "SUBTOTAL_FIELD", "One-time ATNO Items Sub-Total Amount (Next Month Upcoming Order)"
)
# Open question with Bark: do Ship Now items count toward the threshold?
SHIP_NOW_FIELD = "One-time Ship Now Items Sub-Total Amount (Next Month Upcoming Order)"
INCLUDE_SHIP_NOW = os.getenv("INCLUDE_SHIP_NOW", "false").lower() == "true"

# Tier floors: T1 = any add-on, T2 = $35+, T3 = $55+  (Dec / Jan ATB promo)
TIER_FLOORS = [Decimal(x) for x in os.getenv("TIER_FLOORS", "0.01,35,55").split(",")]

PROMO_NAME = os.getenv("PROMO_NAME", "Get Ready for the New Year")
PROP_PREFIX = os.getenv("PROP_PREFIX", "ATB Promo")

LOOKBACK_HOURS = int(os.getenv("LOOKBACK_HOURS", "24"))
WRITE_MODE = os.getenv("WRITE_MODE", "bulk")  # bulk | patch
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"
DRY_RUN_CSV = os.getenv("DRY_RUN_CSV", "dry_run_output.csv")

# Test / rollout controls
MODE = os.getenv("MODE", "sync")  # sync | cleanup (removes the ATB Promo properties)
TEST_PROFILE_ID = os.getenv("TEST_PROFILE_ID", "").strip()  # write ONLY this profile, no events read
TEST_SUBTOTAL = os.getenv("TEST_SUBTOTAL", "").strip()  # subtotal to use for TEST_PROFILE_ID
MAX_PROFILES = int(os.getenv("MAX_PROFILES", "0") or 0)  # 0 = no limit

BULK_BATCH = 10_000  # Klaviyo bulk import max profiles per job
CENT = Decimal("0.01")


# --------------------------------------------------------------------------- tiers

def tier_for(subtotal: Decimal) -> dict:
    """Return tier fields for an add-on subtotal. Pure function, unit-tested."""
    subtotal = subtotal.quantize(CENT, rounding=ROUND_HALF_UP)
    tier = sum(1 for floor in TIER_FLOORS if subtotal >= floor)
    top = len(TIER_FLOORS)

    if tier == top:
        next_tier, to_next = None, None  # everything unlocked
    elif tier == 0:
        next_tier, to_next = 1, None  # no add-ons yet: copy says "add anything"
    else:
        next_tier = tier + 1
        to_next = (TIER_FLOORS[tier] - subtotal).quantize(CENT)

    return {
        "subtotal": subtotal,
        "tier": tier,
        "next_tier": next_tier,
        "to_next": to_next,
    }


def property_names() -> list[str]:
    p = PROP_PREFIX
    return [f"{p} Name", f"{p} Add-On Subtotal", f"{p} Tier", f"{p} Next Tier", f"{p} Updated At"]


def to_properties(fields: dict, run_date: str) -> dict:
    p = PROP_PREFIX
    return {
        f"{p} Name": PROMO_NAME,
        f"{p} Add-On Subtotal": float(fields["subtotal"]),
        f"{p} Tier": fields["tier"],
        f"{p} Next Tier": fields["next_tier"],
        # The email calculates $ to next tier from the subtotal (floatadd/abs).
        # Templates should only show the personalised banner when this equals today.
        # Stored as a number (YYYYMMDD) so Klaviyo doesn't turn it into a date and
        # shift it by timezone.
        f"{p} Updated At": int(run_date.replace("-", "")),
    }


# --------------------------------------------------------------------------- http

def api_key() -> str:
    key = os.getenv("KLAVIYO_API_KEY")
    if key:
        return key
    secret = os.getenv("KLAVIYO_API_KEY_SECRET")  # projects/<p>/secrets/<name>/versions/latest
    if secret:
        from google.cloud import secretmanager  # only needed for this path

        client = secretmanager.SecretManagerServiceClient()
        return client.access_secret_version(name=secret).payload.data.decode().strip()
    sys.exit("No Klaviyo key: set KLAVIYO_API_KEY (from Secret Manager) or KLAVIYO_API_KEY_SECRET")


class Klaviyo:
    def __init__(self, key: str):
        self.s = requests.Session()
        self.s.headers.update(
            {
                "Authorization": f"Klaviyo-API-Key {key}",
                "revision": REVISION,
                "accept": "application/vnd.api+json",
                "content-type": "application/vnd.api+json",
            }
        )

    def request(self, method: str, url: str, **kw) -> requests.Response:
        for attempt in range(8):
            r = self.s.request(method, url, timeout=60, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                wait = float(r.headers.get("Retry-After", 2 ** attempt))
                log.warning("%s %s -> %s, retrying in %.0fs", method, url[:80], r.status_code, wait)
                time.sleep(min(wait, 60))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"{method} {url} -> {r.status_code}: {r.text[:500]}")
            return r
        raise RuntimeError(f"{method} {url} kept failing after retries")

    def events_since(self, since: datetime) -> Iterator[dict]:
        url = f"{API}/events"
        params = {
            "filter": f'and(equals(metric_id,"{METRIC_ID}"),'
            f"greater-or-equal(datetime,{since.strftime('%Y-%m-%dT%H:%M:%SZ')}))",
            "fields[event]": "datetime,event_properties",
            "page[size]": "200",
            "sort": "datetime",
        }
        while url:
            body = self.request("GET", url, params=params).json()
            yield from body.get("data", [])
            url, params = body.get("links", {}).get("next"), None  # next link carries params

    def bulk_import(self, rows: list[tuple[str, dict]]) -> str:
        payload = {
            "data": {
                "type": "profile-bulk-import-job",
                "attributes": {
                    "profiles": {
                        "data": [
                            {"type": "profile", "id": pid, "attributes": {"properties": props}}
                            for pid, props in rows
                        ]
                    }
                },
            }
        }
        r = self.request("POST", f"{API}/profile-bulk-import-jobs", data=json.dumps(payload))
        return r.json()["data"]["id"]

    def wait_for_job(self, job_id: str, timeout_s: int = 1800) -> dict:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            attrs = self.request("GET", f"{API}/profile-bulk-import-jobs/{job_id}").json()["data"][
                "attributes"
            ]
            if attrs["status"] in ("complete", "cancelled", "failed"):
                return attrs
            time.sleep(10)
        raise RuntimeError(f"bulk import job {job_id} did not finish in {timeout_s}s")

    def job_errors(self, job_id: str) -> list[dict]:
        url = f"{API}/profile-bulk-import-jobs/{job_id}/import-errors"
        errors = []
        while url:
            body = self.request("GET", url).json()
            errors.extend(body.get("data", []))
            url = body.get("links", {}).get("next")
        return errors

    def patch_profile(self, pid: str, props: dict) -> None:
        payload = {"data": {"type": "profile", "id": pid, "attributes": {"properties": props}}}
        self.request("PATCH", f"{API}/profiles/{pid}", data=json.dumps(payload))

    def unset_properties(self, pid: str, names: list[str]) -> None:
        payload = {
            "data": {
                "type": "profile",
                "id": pid,
                "attributes": {},
                "meta": {"patch_properties": {"unset": names}},
            }
        }
        self.request("PATCH", f"{API}/profiles/{pid}", data=json.dumps(payload))


# --------------------------------------------------------------------------- run

def latest_per_profile(events: Iterator[dict]) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for e in events:
        pid = (((e.get("relationships") or {}).get("profile") or {}).get("data") or {}).get("id")
        if not pid:
            continue
        if pid not in latest or e["attributes"]["datetime"] >= latest[pid]["attributes"]["datetime"]:
            latest[pid] = e
    return latest


def subtotal_from(props: dict) -> Decimal | None:
    raw = props.get(SUBTOTAL_FIELD)
    if raw is None:
        return None
    total = Decimal(str(raw))
    if INCLUDE_SHIP_NOW:
        total += Decimal(str(props.get(SHIP_NOW_FIELD) or 0))
    return total


def build_rows(k: "Klaviyo", now: datetime, run_date: str, since: datetime):
    """Return [(profile_id, properties)] for this run, or None if there's nothing to do."""
    if TEST_PROFILE_ID:
        if MODE == "sync" and not TEST_SUBTOTAL:
            log.error("TEST_PROFILE_ID needs TEST_SUBTOTAL (e.g. 37.00) in sync mode")
            return None
        fields = tier_for(Decimal(TEST_SUBTOTAL or "0"))
        log.info("Test profile only: %s, subtotal %s -> tier %s", TEST_PROFILE_ID, fields["subtotal"], fields["tier"])
        return [(TEST_PROFILE_ID, to_properties(fields, run_date))]

    log.info("Pulling metric %s events since %s", METRIC_ID, since.isoformat())
    latest = latest_per_profile(k.events_since(since))
    log.info("%d profiles with an event", len(latest))
    if not latest:
        log.error("No events found. Has today's BigQuery sync run yet?")
        return None

    rows, skipped = [], 0
    tier_counts: dict[int, int] = {}
    for pid, e in latest.items():
        subtotal = subtotal_from(e["attributes"].get("event_properties") or {})
        if subtotal is None:
            skipped += 1
            continue
        fields = tier_for(subtotal)
        tier_counts[fields["tier"]] = tier_counts.get(fields["tier"], 0) + 1
        rows.append((pid, to_properties(fields, run_date)))

    log.info("Tier mix: %s | skipped (no subtotal): %d", dict(sorted(tier_counts.items())), skipped)
    return rows


def cleanup(k: "Klaviyo", pids: list[str]) -> int:
    names = property_names()
    if DRY_RUN:
        log.info("DRY_RUN cleanup: would remove %s from %d profiles", names, len(pids))
        return 0
    failed = 0
    for n, pid in enumerate(pids, 1):
        try:
            k.unset_properties(pid, names)
        except RuntimeError as exc:
            failed += 1
            log.warning("Cleanup %s failed: %s", pid, exc)
        if n % 1000 == 0:
            log.info("Cleaned %d/%d", n, len(pids))
    log.info("Cleanup done: %d profiles, %d failed", len(pids) - failed, failed)
    return 1 if failed else 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now = datetime.now(timezone.utc)
    run_date = now.strftime("%Y-%m-%d")
    since = now - timedelta(hours=LOOKBACK_HOURS)

    log.info(
        "MODE=%s DRY_RUN=%s TEST_PROFILE_ID=%s MAX_PROFILES=%s",
        MODE, DRY_RUN, TEST_PROFILE_ID or "-", MAX_PROFILES or "no limit",
    )
    k = Klaviyo(api_key())
    rows = build_rows(k, now, run_date, since)
    if rows is None:
        return 1

    if MAX_PROFILES and len(rows) > MAX_PROFILES:
        rows = sorted(rows)[:MAX_PROFILES]  # stable pick, so a rerun hits the same profiles
        log.info("MAX_PROFILES: limited this run to %d profiles", len(rows))

    if MODE == "cleanup":
        return cleanup(k, [pid for pid, _ in rows])

    if DRY_RUN:
        with open(DRY_RUN_CSV, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["profile_id", *rows[0][1].keys()] if rows else ["profile_id"])
            for pid, props in rows:
                w.writerow([pid, *props.values()])
        log.info("DRY_RUN: wrote %d rows to %s, nothing sent to Klaviyo", len(rows), DRY_RUN_CSV)
        return 0

    failed = 0
    if WRITE_MODE == "bulk":
        for i in range(0, len(rows), BULK_BATCH):
            batch = rows[i : i + BULK_BATCH]
            job_id = k.bulk_import(batch)
            attrs = k.wait_for_job(job_id)
            log.info(
                "Job %s %s: %s/%s done, %s failed",
                job_id, attrs["status"], attrs.get("completed_count"),
                attrs.get("total_count"), attrs.get("failed_count"),
            )
            if attrs.get("failed_count"):
                failed += attrs["failed_count"]
                for err in k.job_errors(job_id)[:20]:
                    log.warning("Import error: %s", err.get("attributes"))
    else:
        for n, (pid, props) in enumerate(rows, 1):
            try:
                k.patch_profile(pid, props)
            except RuntimeError as exc:
                failed += 1
                log.warning("PATCH %s failed: %s", pid, exc)
            if n % 1000 == 0:
                log.info("Patched %d/%d", n, len(rows))

    log.info("Done: %d profiles written, %d failed", len(rows) - failed, failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
