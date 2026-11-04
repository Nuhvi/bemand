"""Download Bitcoin difficulty and market-price data from blockchain.info.

Data is cached on disk in ``data/``. If a cached file is younger than
``MAX_AGE`` it is reused; otherwise it is re-downloaded. This keeps repeated
runs of the analysis instant while still refreshing roughly once a day.

The chart endpoints lag: ``charts/difficulty`` and even the legacy
``q/getdifficulty`` have served a difficulty from *before* a retarget for a
week (2026-10-29 → 2026-11-04 they were stuck at the 2026-10-15 value), and
``charts/market-price`` stops a day or so behind the ticker. A tracker built on
the raw chart therefore reports a week-old price while claiming to be refreshed.

So after fetching a chart its tail is reconciled against live data:

* ``difficulty`` — the difficulty in force is decoded from the ``bits`` of the
  blocks themselves. Any retarget between the chart's last point and the chain
  tip is recovered from the period-boundary blocks (``height % 2016 == 0``),
  and each missing day gets the difficulty in force at the end of that day.
* ``market_price`` — the missing tail is appended from the live ticker.

Reconciled points are written back to the cache, so an offline run still sees
them. If the live sources are unreachable the cached series is used unchanged.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import requests

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
API = "https://api.blockchain.info/charts/{chart}"
LATEST_BLOCK = "https://blockchain.info/latestblock"
BLOCK_HEIGHT = "https://blockchain.info/block-height/{height}"
TICKER = "https://blockchain.info/ticker"

# Charts we want. Chosen because both have full history back to 2009.
CHARTS = {
    "difficulty": "difficulty",  # daily network difficulty
    "market_price": "market-price",  # daily USD market price
}

# Re-download anything older than this (in seconds). ~22 hours.
MAX_AGE = int(22 * 3600)

# Retarget cadence: difficulty is constant for 2016 blocks, then changes at the
# next multiple of 2016 (the block at that height already carries the new bits).
BLOCKS_PER_PERIOD = 2016
SECONDS_PER_DAY = 86400


def _cache_path(chart: str) -> Path:
    return DATA_DIR / f"{chart}.json"


def _is_fresh(path: Path, max_age: int = MAX_AGE, tolerance: int = 2 * 86400) -> bool:
    """Fresh if the file is recent AND its *last data point* is recent.

    Judging freshness only by file mtime is unreliable: a fresh ``git
    checkout`` restamps every file to "now", so a month-old cache would
    silently pass the check. We instead read the last point's unix time and
    require it to be within ``max_age + tolerance`` of now (tolerance covers
    the source feeds updating daily rather than continuously).
    """
    if not path.exists():
        return False
    try:
        with open(path) as fh:
            data = json.load(fh)
        last_x = data["values"][-1]["x"]
    except (OSError, KeyError, IndexError, ValueError):
        return False
    age = time.time() - last_x
    return age < max_age + tolerance


def _get_json(url: str, params: dict | None = None) -> dict:
    resp = requests.get(url, params=params, timeout=60)
    resp.raise_for_status()
    return resp.json()


def _day_start(ts: int) -> int:
    """Unix timestamp of the 00:00 UTC start of the day containing ``ts``."""
    return (int(ts) // SECONDS_PER_DAY) * SECONDS_PER_DAY


def difficulty_from_bits(bits: int) -> float:
    """Difficulty encoded in a block header's compact ``bits`` target.

    ``target = mantissa * 256 ** (exponent - 3)`` and
    ``difficulty = 0xFFFF * 2 ** 208 / target`` — the same definition the
    chart uses, so a pre-retarget block reproduces the cached value exactly.
    """
    exponent, mantissa = bits >> 24, bits & 0xFFFFFF
    if mantissa <= 0:
        raise ValueError(f"invalid compact target bits={bits:#x}")
    return (0xFFFF * 2**208) / (mantissa * 256 ** (exponent - 3))


def _block_at_height(height: int) -> dict:
    """Return ``{height, time, difficulty}`` for the block at ``height``."""
    data = _get_json(BLOCK_HEIGHT.format(height=height), {"format": "json"})
    blocks = data.get("blocks") or []
    if not blocks:
        raise ValueError(f"no block returned for height {height}")
    block = blocks[0]
    return {
        "height": block["height"],
        "time": int(block["time"]),
        "difficulty": difficulty_from_bits(int(block["bits"])),
    }


def _period_boundaries(tip_height: int, until_ts: int, max_lookback: int = 40) -> list[dict]:
    """Retarget blocks from ``until_ts`` up to ``tip_height``, oldest first.

    Walks back one 2016-block period at a time until it reaches a boundary at or
    before ``until_ts``, so a week-old cache costs one or two extra requests
    (a fresh one costs none).
    """
    out: list[dict] = []
    k = tip_height // BLOCKS_PER_PERIOD
    while k >= 1 and len(out) < max_lookback:
        block = _block_at_height(k * BLOCKS_PER_PERIOD)
        out.append(block)
        if block["time"] <= until_ts:
            break
        k -= 1
    return sorted(out, key=lambda b: b["time"])


def _difficulty_in_force(boundaries: list[dict], when_ts: int, fallback: float) -> float:
    """Difficulty in force at ``when_ts`` given the retarget boundaries."""
    value = fallback
    for block in boundaries:
        if block["time"] > when_ts:
            break
        value = block["difficulty"]
    return value


def _reconcile_difficulty(chart: dict) -> tuple[dict, bool]:
    """Extend the difficulty series to the chain tip using block headers."""
    values = list(chart.get("values") or [])
    if not values:
        return chart, False
    last_x, last_y = int(values[-1]["x"]), float(values[-1]["y"])

    tip = _get_json(LATEST_BLOCK)
    tip_day = _day_start(tip["time"])
    boundaries = _period_boundaries(int(tip["height"]), last_x)

    # The cached last point should agree with what was actually in force then;
    # if it does not, the feed is wrong in a way we cannot repair by appending.
    in_force = _difficulty_in_force(boundaries, last_x + SECONDS_PER_DAY - 1, last_y)
    if abs(in_force / last_y - 1) > 1e-4:
        print(
            f"[download] warning: cached difficulty {last_y:,.0f} on "
            f"{datetime.fromtimestamp(last_x, timezone.utc):%Y-%m-%d} disagrees with "
            f"on-chain {in_force:,.0f}",
            file=sys.stderr,
        )

    if tip_day <= last_x:
        return chart, False

    rows = {int(p["x"]): float(p["y"]) for p in values}
    for day in range(last_x + SECONDS_PER_DAY, tip_day + SECONDS_PER_DAY, SECONDS_PER_DAY):
        rows[day] = _difficulty_in_force(boundaries, day + SECONDS_PER_DAY - 1, last_y)

    chart = {**chart, "values": [{"x": x, "y": rows[x]} for x in sorted(rows)]}
    return chart, True


def _reconcile_price(chart: dict) -> tuple[dict, bool]:
    """Append/refresh today's price from the live blockchain.info ticker."""
    values = list(chart.get("values") or [])
    if not values:
        return chart, False
    ticker = _get_json(TICKER)
    spot = float(ticker["USD"]["last"])
    today = _day_start(int(time.time()))

    rows = {int(p["x"]): float(p["y"]) for p in values}
    if today in rows:
        if rows[today] == spot:
            return chart, False
    elif today < max(rows):
        # The chart is ahead of the ticker's day rollover; leave it alone.
        return chart, False

    rows[today] = spot
    chart = {**chart, "values": [{"x": x, "y": rows[x]} for x in sorted(rows)]}
    return chart, True


_RECONCILERS = {
    "difficulty": _reconcile_difficulty,
    "market_price": _reconcile_price,
}


def _reconcile(chart_key: str, data: dict) -> tuple[dict, bool]:
    """Reconcile a chart's tail against live data; keep the series on failure."""
    try:
        return _RECONCILERS[chart_key](data)
    except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
        print(
            f"[download] warning: could not reconcile {chart_key} against live data "
            f"({exc}); using the cached series",
            file=sys.stderr,
        )
        return data, False


def fetch_chart(chart: str, force: bool = False, max_age: int = MAX_AGE) -> dict:
    """Return parsed chart JSON, downloading if missing or stale.

    The tail is always reconciled against live data — the chart endpoints lag
    by days even when the cached file is "fresh" by timestamp.
    """
    params = {"timespan": "all", "format": "json", "sampled": "false"}
    path = _cache_path(chart)
    downloaded = False
    if not force and _is_fresh(path, max_age):
        with open(path) as fh:
            data = json.load(fh)
    else:
        data = _get_json(API.format(chart=CHARTS[chart]), params)
        downloaded = True

    data, changed = _reconcile(chart, data)

    if changed or downloaded:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with open(path, "w") as fh:
                json.dump(data, fh)
        except OSError as exc:  # read-only checkout: still usable in memory
            print(f"[download] warning: could not write {path} ({exc})", file=sys.stderr)
    return data


def stale_files() -> list[str]:
    """Names of cached charts that need refreshing (or that are missing)."""
    return [c for c in CHARTS if not _is_fresh(_cache_path(c))]


def all_charts(force: bool = False, max_age: int = MAX_AGE) -> dict[str, dict]:
    """Fetch every configured chart, returning {chart_key: chart_json}."""
    out = {}
    for chart in CHARTS:
        out[chart] = fetch_chart(chart, force=force, max_age=max_age)
    return out
