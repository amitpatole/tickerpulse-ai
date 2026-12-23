import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from backend.config import Config
from backend.jobs import morning_briefing
from backend.services import assetfeed_mentions

LAST_DAY = date.today() - timedelta(days=2)
# Fixed calendar days for anything that depends on weekday or weekend.
TUESDAY = date(2026, 3, 10)
SATURDAY = date(2026, 3, 14)
SUNDAY = date(2026, 3, 15)


def _series(values, end=LAST_DAY):
    """Daily points ending on ``end``, oldest first."""
    start = end - timedelta(days=len(values) - 1)
    return [
        {"date": (start + timedelta(days=i)).isoformat(), "value": value}
        for i, value in enumerate(values)
    ]


def _response(values=None, status=200, end=LAST_DAY):
    response = MagicMock(status_code=status)
    response.json.return_value = {"success": True, "data": {"series": _series(values or [], end)}}
    return response


def _stock(ticker, market="US"):
    return {"ticker": ticker, "name": ticker, "market": market}


class AssetFeedMentionsTest(unittest.TestCase):
    def setUp(self) -> None:
        key = patch.object(Config, "ASSETFEED_API_KEY", "test-key", create=True)
        key.start()
        self.addCleanup(key.stop)
        get = patch.object(assetfeed_mentions.requests, "get")
        self.get = get.start()
        self.addCleanup(get.stop)

    def test_off_without_key(self) -> None:
        with patch.object(Config, "ASSETFEED_API_KEY", ""):
            self.assertEqual(assetfeed_mentions.mention_lines([_stock("NVDA")]), [])
        self.get.assert_not_called()

    def test_requests_seven_days_of_stock_mentions(self) -> None:
        self.get.return_value = _response([10] * 7)

        assetfeed_mentions.mention_lines([_stock("NVDA")])

        self.get.assert_called_once_with(
            "https://api.assetfeed.com/api/v2/get_chart_data",
            params={"class": "stock", "identifier": "NVDA", "kind": "mentions", "days": 7},
            headers={"Authorization": "Bearer test-key"},
            timeout=10,
        )

    def _line(self, values, end):
        self.get.return_value = _response(values, end=end)
        return assetfeed_mentions.mention_lines([_stock("NVDA")])[0]

    def test_compares_latest_weekday_with_earlier_weekdays(self) -> None:
        cases = [
            (250, "2.5x the average of the 4 weekdays before (far more than usual)"),
            (40, "0.4x the average of the 4 weekdays before (far less than usual)"),
            (110, "1.1x the average of the 4 weekdays before"),
        ]
        for latest, comparison in cases:
            with self.subTest(latest=latest):
                # Wed, Thu, Fri, Sat, Sun, Mon, Tue
                self.assertEqual(
                    self._line([100, 100, 100, 7, 9, 100, latest], TUESDAY),
                    f"NVDA: {latest} mentions on 2026-03-10, {comparison}",
                )

    def test_quiet_weekend_is_not_called_unusual(self) -> None:
        cases = [
            # Sun .. Sat and Mon .. Sun: busy weekdays, quiet weekend.
            ([80, 510, 500, 520, 480, 505, 90], SATURDAY, "NVDA: 90 mentions on 2026-03-14"),
            ([510, 500, 520, 480, 505, 90, 80], SUNDAY, "NVDA: 80 mentions on 2026-03-15"),
        ]
        for values, end, expected in cases:
            with self.subTest(end=end):
                self.assertEqual(self._line(values, end), expected)

    def test_no_comparison_from_too_few_weekdays(self) -> None:
        # Fri, Sat, Sun, Mon, Tue: only two earlier weekdays.
        self.assertEqual(
            self._line([500, 90, 80, 500, 900], TUESDAY),
            "NVDA: 900 mentions on 2026-03-10",
        )

    def test_no_comparison_from_empty_days(self) -> None:
        self.assertEqual(
            self._line([0, 0, 0, 0, 0, 0, 9], TUESDAY),
            "NVDA: 9 mentions on 2026-03-10",
        )

    def test_week_ending_the_day_before_yesterday(self) -> None:
        self.get.return_value = _response([10] * 7)

        line = assetfeed_mentions.mention_lines([_stock("NVDA")])[0]

        self.assertTrue(line.startswith(f"NVDA: 10 mentions on {LAST_DAY.isoformat()}"))
        self.assertNotIn("than usual", line)

    def test_unsorted_series_still_uses_newest_date(self) -> None:
        response = _response([5, 5, 5, 5, 5, 5, 20], end=TUESDAY)
        response.json.return_value["data"]["series"].reverse()
        self.get.return_value = response

        line = assetfeed_mentions.mention_lines([_stock("NVDA")])[0]

        self.assertIn("20 mentions on 2026-03-10, 4.0x", line)

    def test_only_us_tickers_and_at_most_ten(self) -> None:
        self.get.return_value = _response([1] * 7)
        watchlist = [_stock("RELIANCE.NS", "India")] + [_stock(f"T{i}") for i in range(15)]

        lines = assetfeed_mentions.mention_lines(watchlist)

        self.assertEqual(len(lines), 10)
        sent = [call.kwargs["params"]["identifier"] for call in self.get.call_args_list]
        self.assertEqual(sent, [f"T{i}" for i in range(10)])

    def test_ticker_without_data_is_skipped(self) -> None:
        self.get.side_effect = [_response(status=422), _response([]), _response([3] * 7)]

        lines = assetfeed_mentions.mention_lines([_stock("AAA"), _stock("BBB"), _stock("CCC")])

        self.assertEqual([line.split(":")[0] for line in lines], ["CCC"])

    def test_stops_asking_when_key_or_service_fails(self) -> None:
        failures = [
            _response(status=401),
            _response(status=403),
            _response(status=429),
            _response(status=500),
            requests.ConnectionError("down"),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                self.get.reset_mock()
                self.get.side_effect = [_response([3] * 7), failure, _response([3] * 7)]

                lines = assetfeed_mentions.mention_lines(
                    [_stock("AAA"), _stock("BBB"), _stock("CCC")]
                )

                self.assertEqual(len(lines), 1)
                self.assertEqual(self.get.call_count, 2)

    def test_malformed_payload_is_skipped(self) -> None:
        broken = MagicMock(status_code=200)
        broken.json.return_value = {"success": True, "data": None}
        self.get.side_effect = [broken, _response([3] * 7)]

        lines = assetfeed_mentions.mention_lines([_stock("AAA"), _stock("BBB")])

        self.assertEqual([line.split(":")[0] for line in lines], ["BBB"])


class MorningBriefingMentionsTest(unittest.TestCase):
    def _run_briefing(self, key):
        registry = MagicMock()
        registry.run_agent.return_value = MagicMock(
            status="success", output="agent text", estimated_cost=0.0
        )
        sent = {}
        history = {}
        with tempfile.TemporaryDirectory() as tmpdir, \
                patch.object(Config, "DB_PATH", str(Path(tmpdir) / "test.db")), \
                patch.object(Config, "ASSETFEED_API_KEY", key, create=True), \
                patch.object(morning_briefing, "_get_agent_registry", return_value=registry), \
                patch.object(morning_briefing, "_get_watchlist", return_value=[_stock("NVDA")]), \
                patch.object(morning_briefing, "_send_sse", side_effect=sent.__setitem__), \
                patch("backend.jobs._helpers.save_job_history", side_effect=lambda **kw: history.update(kw)), \
                patch("backend.jobs._helpers._send_sse"), \
                patch.object(assetfeed_mentions.requests, "get",
                             return_value=_response([10] * 6 + [30], end=TUESDAY)):
            morning_briefing.run_morning_briefing()
        return sent["morning_briefing"]["briefing"], history["result_summary"]

    def test_mentions_reach_briefing_and_job_history(self) -> None:
        briefing, summary = self._run_briefing("test-key")

        line = "NVDA: 30 mentions on 2026-03-10, 3.0x"
        self.assertIn(f"## Mentions (AssetFeed)\n- {line}", briefing)
        self.assertIn(line, summary)

    def test_briefing_unchanged_without_key(self) -> None:
        briefing, summary = self._run_briefing("")

        self.assertNotIn("Mentions", briefing)
        self.assertNotIn("mentions", summary)


if __name__ == "__main__":
    unittest.main()
