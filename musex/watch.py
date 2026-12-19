"""Sampled keyword activity, not an X firehose or a market alert."""
from __future__ import annotations

import statistics
from . import util


def sample(store, word, result, *, window_seconds, now, count):
    """Use only comparable windows and unique posts; never train on errors."""
    legs = ",".join(sorted(l["name"] for l in result["legs"] if l["kind"] == "ok"))
    key = util.stable_key("watch-v2", word, legs, window_seconds, count)
    hist = store.cache_get(key) or []
    bucket = int(now // window_seconds)
    recent = {str(p["id"]): p for p in result["posts"]
              if p.get("id") and now - window_seconds <= (p.get("timestamp") or 0) <= now}
    n = len(recent)
    engagement = sum((p.get("likes") or 0) + (p.get("reposts") or 0) for p in recent.values())
    baseline = [s for s in hist if s["bucket"] < bucket]
    base_n = statistics.median([s["posts"] for s in baseline]) if baseline else None
    base_e = statistics.median([s["engagement"] for s in baseline]) if baseline else None
    saturated = n >= count
    if result.get("outcome") == "upstream_failure" or not legs:
        verdict = "unavailable"
    elif result.get("cached"):
        verdict = "cached_sample"
    elif any(s["bucket"] == bucket for s in hist):
        verdict = "already_sampled"
    elif saturated:
        verdict = "saturated"
    elif len(baseline) < 3:
        verdict = "warming_up"
    elif base_n and n >= 5 and n >= 2 * base_n:
        verdict = "RISING"
    elif base_e and engagement >= 20 and engagement >= 3 * base_e:
        verdict = "RISING"
    elif base_n and n * 2 <= base_n:
        verdict = "falling"
    else:
        verdict = "steady"
    if verdict not in ("unavailable", "cached_sample", "already_sampled", "saturated"):
        hist = (baseline + [{"bucket": bucket, "posts": n, "engagement": engagement}])[-50:]
        store.cache_put(key, hist, 30 * 24 * 3600)
    return {"word": word, "posts": n, "engagement": engagement,
            "baseline_posts": base_n, "baseline_engagement": base_e, "verdict": verdict,
            "legs": legs, "samples": len(hist), "window_seconds": window_seconds,
            "saturated": saturated, "coverage": "sampled", "observed_at": int(now)}
