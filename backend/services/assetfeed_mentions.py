"""Optional daily mention counts from AssetFeed for the morning briefing.

Off unless ``ASSETFEED_API_KEY`` is set. The counts are daily (UTC) and can lag
by a day or two, so every line carries the date it belongs to. They are counts
of mentions, not prices or trading signals.

Weekends are much quieter than weekdays, so a day is only compared with days of
the same kind: weekdays with weekdays, weekend days with weekend days.

API reference: https://assetfeed.com/market-data/api
"""
import logging
from datetime import date
from typing import Dict, List, Optional

import requests

from backend.config import Config

logger = logging.getLogger(__name__)

URL = 'https://api.assetfeed.com/api/v2/get_chart_data'
DAYS = 7
MAX_TICKERS = 10
# Fewer earlier days of the same kind is too little to call a day unusual.
MIN_EARLIER_DAYS = 3


def mention_lines(watchlist: List[dict]) -> List[str]:
    """Return one line per US ticker that has mention data, or ``[]``."""
    api_key = Config.ASSETFEED_API_KEY
    if not api_key:
        return []

    tickers = [s['ticker'] for s in watchlist if (s.get('market') or 'US') == 'US']
    lines = []
    for ticker in tickers[:MAX_TICKERS]:
        try:
            response = requests.get(
                URL,
                params={'class': 'stock', 'identifier': ticker,
                        'kind': 'mentions', 'days': DAYS},
                headers={'Authorization': f'Bearer {api_key}'},
                timeout=10,
            )
        except requests.RequestException as exc:
            logger.warning("AssetFeed request failed: %s", exc)
            break

        # A rejected key, a rate limit or an outage will not improve on the
        # next ticker.
        if response.status_code in (401, 403, 429) or response.status_code >= 500:
            logger.warning("AssetFeed returned HTTP %s", response.status_code)
            break
        if response.status_code != 200:
            continue

        line = _describe(ticker, response)
        if line:
            lines.append(line)
    return lines


def _describe(ticker: str, response: requests.Response) -> Optional[str]:
    """Compare the newest day with the earlier days of the same kind."""
    try:
        series: List[Dict] = response.json()['data']['series']
        points = sorted(
            (date.fromisoformat(p['date']), int(p['value'])) for p in series
        )
    except (ValueError, KeyError, TypeError):
        logger.warning("Unexpected AssetFeed response for %s", ticker)
        return None
    if not points:
        return None

    last_date, last_value = points[-1]
    line = f"{ticker}: {last_value} mentions on {last_date.isoformat()}"

    weekend = _is_weekend(last_date)
    earlier = [value for day, value in points[:-1] if _is_weekend(day) == weekend]
    if len(earlier) < MIN_EARLIER_DAYS or not sum(earlier):
        return line

    ratio = last_value * len(earlier) / sum(earlier)
    kind = 'weekend days' if weekend else 'weekdays'
    line += f", {ratio:.1f}x the average of the {len(earlier)} {kind} before"
    if ratio >= 2:
        line += " (far more than usual)"
    elif ratio <= 0.5:
        line += " (far less than usual)"
    return line


def _is_weekend(day: date) -> bool:
    return day.weekday() >= 5
