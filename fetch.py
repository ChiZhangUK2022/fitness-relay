#!/usr/bin/env python3
"""Pull real numbers from Garmin Connect and push them to the relay Worker.

Runs hourly on GitHub Actions. Reads a cached session token from the Worker so
it almost never has to do a full email/password login (which is what Garmin's
bot-protection dislikes). Needs these env vars (set as GitHub secrets):
    GARMIN_EMAIL, GARMIN_PASSWORD, WORKER_URL, PUSH_KEY
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone

import requests
from garminconnect import Garmin

WORKER = os.environ["WORKER_URL"].rstrip("/")
PUSH_KEY = os.environ["PUSH_KEY"]
WATCH_KEY = os.environ.get("WATCH_KEY")
EMAIL = os.environ.get("GARMIN_EMAIL")
PASSWORD = os.environ.get("GARMIN_PASSWORD")


def current_metrics():
    # Read what the relay already holds, so we can preserve last-known values.
    if not WATCH_KEY:
        return {}
    try:
        r = requests.get(f"{WORKER}/data", params={"key": WATCH_KEY}, timeout=15)
        if r.ok:
            return r.json()
    except Exception as e:
        print("read current failed:", e)
    return {}


def get_session():
    try:
        r = requests.get(f"{WORKER}/session", params={"key": PUSH_KEY}, timeout=30)
        if r.ok and r.text.strip():
            return r.text.strip()
    except Exception as e:
        print("session fetch failed:", e)
    return None


def put_session(token):
    try:
        requests.put(f"{WORKER}/session", params={"key": PUSH_KEY},
                     data=token, timeout=30)
    except Exception as e:
        print("session save failed:", e)


def put_metrics(obj):
    r = requests.put(f"{WORKER}/metrics", params={"key": PUSH_KEY},
                     data=json.dumps(obj), timeout=30)
    print("push metrics:", r.status_code, r.text[:200])


def login():
    # garminconnect.login() accepts a base64 token (>512 chars) and resumes it;
    # if the token is missing or stale it falls back to email/password itself.
    g = Garmin(EMAIL, PASSWORD)
    g.login(get_session())
    return g


def local_offset_hours(g):
    # GitHub runs in UTC, but Garmin files your data under your watch's local
    # date, so work out the watch's current UTC offset. Best source first:
    #   1. what the watch itself last reported to the Worker (instant on landing)
    #   2. Garmin's daily summary (tagged with the zone as soon as the watch syncs)
    #   3. your most recent sleep or activity
    # Falls back to 0 (UTC).
    try:
        r = requests.get(f"{WORKER}/tz", params={"key": PUSH_KEY}, timeout=15)
        tz = r.json().get("tz") if r.ok else None
        if isinstance(tz, int):
            print("offset source: watch")
            return tz / 3600.0
    except Exception as e:
        print("watch tz read failed:", e)

    utc_today = datetime.now(timezone.utc).date()
    for d in (utc_today + timedelta(days=1), utc_today, utc_today - timedelta(days=1)):
        try:
            s = g.get_user_summary(d.isoformat()) or {}
            gmt, loc = s.get("wellnessStartTimeGmt"), s.get("wellnessStartTimeLocal")
            if gmt and loc:  # days that haven't started yet come back empty
                fmt = "%Y-%m-%dT%H:%M:%S.%f"
                delta = datetime.strptime(loc, fmt) - datetime.strptime(gmt, fmt)
                print("offset source: Garmin daily summary", d)
                return delta.total_seconds() / 3600.0
        except Exception:
            pass

    print("offset source: latest sleep/activity")
    best_ms, best_off = None, 0.0
    for d in (utc_today + timedelta(days=1), utc_today, utc_today - timedelta(days=1)):
        try:
            dto = (g.get_sleep_data(d.isoformat()) or {}).get("dailySleepDTO") or {}
            gmt, loc = dto.get("sleepEndTimestampGMT"), dto.get("sleepEndTimestampLocal")
            if gmt and loc and (best_ms is None or gmt > best_ms):
                best_ms, best_off = gmt, (loc - gmt) / 3600000.0
        except Exception:
            pass
    try:
        acts = g.get_activities(0, 1) or []
        a = acts[0] if acts else {}
        if a.get("startTimeGMT") and a.get("startTimeLocal"):
            fmt = "%Y-%m-%d %H:%M:%S"
            gmt = datetime.strptime(a["startTimeGMT"], fmt).replace(tzinfo=timezone.utc)
            loc = datetime.strptime(a["startTimeLocal"], fmt).replace(tzinfo=timezone.utc)
            ms = gmt.timestamp() * 1000
            if best_ms is None or ms > best_ms:
                best_ms, best_off = ms, (loc - gmt).total_seconds() / 3600.0
    except Exception:
        pass
    return best_off


def main():
    # When triggered right after an activity/wake event, give Garmin's cloud a
    # moment to sync + process before we read (set by the workflow for dispatch).
    delay = int(os.environ.get("REFRESH_DELAY", "0"))
    if delay > 0:
        print(f"event-triggered: waiting {delay}s for Garmin to process...")
        time.sleep(delay)

    g = login()
    # Persist the (possibly refreshed) session so next run skips the full login.
    try:
        put_session(g.client.dumps())
    except Exception as e:
        print("dump session failed:", e)

    offset = local_offset_hours(g)
    today = (datetime.now(timezone.utc) + timedelta(hours=offset)).date()
    iso = today.isoformat()
    print(f"watch is on UTC{offset:+g}h -> local date {iso}")
    out = {"ts": iso}

    # Sleep score (today's record = last night)
    try:
        sd = g.get_sleep_data(iso) or {}
        dto = sd.get("dailySleepDTO") or {}
        scores = dto.get("sleepScores") or {}
        overall = (scores.get("overall") or {}).get("value")
        out["sleep"] = int(overall) if overall is not None else None
    except Exception as e:
        print("sleep err:", e)
        out["sleep"] = None

    # Training readiness (today) -- LATEST snapshot. Garmin logs readiness at
    # "reset" moments (wake-up, after a workout); take the most recent by
    # timestamp. (The value continuously drifting on the watch between resets
    # is computed on-device and never uploaded, so this is the freshest the
    # cloud offers.)
    try:
        tr = g.get_training_readiness(iso)
        entry = None
        if isinstance(tr, list) and tr:
            entry = max(tr, key=lambda e: e.get("timestamp") or "")
        elif isinstance(tr, dict):
            entry = tr
        score = entry.get("score") if entry else None
        out["ready"] = int(score) if score is not None else None
    except Exception as e:
        print("ready err:", e)
        out["ready"] = None

    # Weekly swim distance (Monday..today), summed across swim activity types.
    try:
        monday = today - timedelta(days=today.weekday())  # weekday(): Mon=0
        acts = g.get_activities_by_date(monday.isoformat(), iso) or []
        meters = 0.0
        for a in acts:
            tk = ((a.get("activityType") or {}).get("typeKey") or "").lower()
            d = a.get("distance")
            if "swim" in tk and isinstance(d, (int, float)):
                meters += d
        out["swim_mi"] = round(meters / 1609.344, 2)
        out["swim_km"] = round(meters / 1000.0, 2)
    except Exception as e:
        print("swim err:", e)
        out["swim_mi"] = None

    # Garmin computes sleep/readiness a while AFTER you wake, so an early run
    # returns None. Never wipe a good value with null -- keep the last-known one
    # until a later run gets the real number.
    cur = current_metrics()
    for k in ("sleep", "ready", "swim_mi", "swim_km"):
        if out.get(k) is None and cur.get(k) is not None:
            out[k] = cur[k]
            print(f"kept last-known {k}={cur[k]}")

    print("metrics:", out)
    put_metrics(out)


if __name__ == "__main__":
    main()
