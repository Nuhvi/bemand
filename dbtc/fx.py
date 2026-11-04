"""Daily FX rates (USD base) from the ECB reference rates.

Primary source: Frankfurter (https://frankfurter.app), a free, key-less JSON
mirror of the ECB's daily fixings with full history — so the tracking page can
also refresh FX straight from the user's browser.

Fallbacks, in order, so a dead mirror never kills a tracking run:

1. the ECB's own daily XML (``eurofxref-daily.xml``) — today's fixings only,
   which is enough to extend the cache but not to rebuild it;
2. the cached series, with a warning naming the stale date.

This module mirrors ``download.py``: cache to ``data/fx.json`` and re-fetch
only when the newest available date is stale.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

import pandas as pd
import requests

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
API = "https://api.frankfurter.app"
ECB_XML = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
CACHE = "fx.json"

# Currencies tracked (all resolve as units of local currency per 1 USD).
BASE = "USD"
CURRENCIES = ["EUR", "GBP", "JPY", "CHF"]

# ECB XML namespace for the rate cubes.
_ECB_NS = {"e": "http://www.ecb.int/vocabulary/2002-08-01/eurofxref"}

MAX_AGE = int(22 * 3600)  # same policy as download.py


def _cache_path() -> Path:
    return DATA_DIR / CACHE


def _is_fresh(path: Path, max_age: int = MAX_AGE, tolerance: int = 3 * 86400) -> bool:
    """Fresh whenever the cached series contains a rate from ``max_age`` + tol
    of today (ECB is business-days only; weekends/holidays have no new rate)."""
    if not path.exists():
        return False
    try:
        with open(path) as fh:
            data = json.load(fh)
        last = max(data["rates"].keys())
    except (OSError, KeyError, ValueError):
        return False
    age = time.time() - datetime.strptime(last, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    return age < max_age + tolerance


def fetch_series(start: str, end: str) -> dict:
    """Fetch {date: {CUR: rate}} for USD->CURRENCIES between start..end."""
    url = f"{API}/{start}..{end}"
    params = {"from": BASE, "to": ",".join(CURRENCIES)}
    resp = requests.get(url, params=params, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    return {d: r for d, r in data.get("rates", {}).items()}


def fetch_ecb_latest() -> dict:
    """Latest fixing straight from the ECB's daily XML, rebased to USD.

    The XML quotes units of each currency per 1 EUR, so a USD-base rate is
    ``rate_cur / rate_USD`` (and EUR itself is ``1 / rate_USD``). Returns
    ``{date: {CUR: rate}}`` in the same shape as :func:`fetch_series`.
    """
    resp = requests.get(ECB_XML, timeout=60)
    resp.raise_for_status()
    root = ElementTree.fromstring(resp.content)
    day = root.find(".//e:Cube[@time]", _ECB_NS)
    if day is None:
        raise ValueError("no dated Cube in the ECB XML")
    eur = {"EUR": 1.0}
    for cube in day.findall("e:Cube", _ECB_NS):
        eur[cube.get("currency")] = float(cube.get("rate"))
    usd = eur.get("USD")
    if not usd:
        raise ValueError("ECB XML carries no USD rate")
    rates = {c: eur[c] / usd for c in CURRENCIES if c in eur}
    if not rates:
        raise ValueError("ECB XML carried none of the tracked currencies")
    return {day.get("time"): rates}


def load(start: str = "2014-01-01", force: bool = False) -> pd.DataFrame:
    """Return daily USD->CUR rates as a DataFrame indexed by date.

    ``start`` only matters on first fetch; afterwards the cache is extended
    forward in time from its latest stored rate. Rates are forward-filled so
    every calendar day (including WE) has a value.
    """
    path = _cache_path()
    rates: dict[str, dict] = {}
    if path.exists():
        try:
            with open(path) as fh:
                rates = json.load(fh).get("rates", {})
        except (OSError, ValueError):
            rates = {}

    latest = max(rates.keys(), default=None)
    today = date.today().isoformat()
    if force or not _is_fresh(path):
        lo = latest or start
        try:
            rates.update(fetch_series(lo, today))
        except (requests.RequestException, ValueError) as exc:
            print(
                f"[fx] warning: frankfurter unavailable ({exc}); trying the ECB XML",
                file=sys.stderr,
            )
            try:
                rates.update(fetch_ecb_latest())
            except (requests.RequestException, ValueError, ElementTree.ParseError) as exc2:
                if not rates:
                    raise RuntimeError(
                        f"no FX rates available: frankfurter and the ECB XML both "
                        f"failed and there is no cache at {path}"
                    ) from exc2
                print(
                    f"[fx] warning: ECB XML also failed ({exc2}); "
                    f"using cached rates through {max(rates)}",
                    file=sys.stderr,
                )

    if not rates:
        raise RuntimeError(f"no FX rates available (cache at {path})")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as fh:
        json.dump({"base": BASE, "currencies": CURRENCIES, "rates": rates}, fh)

    df = pd.DataFrame(rates).T
    df.index = pd.to_datetime(df.index)
    df = df.sort_index().ffill()
    return df


def stale() -> list[str]:
    """Names of feed components needing refresh (mirror download.stale_files)."""
    paths = [("fx", _cache_path())]
    return [name for name, p in paths if not _is_fresh(p)]


if __name__ == "__main__":
    frame = load(force=True)
    print(frame.tail(3))
