import json
import os
import shutil
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402
import pandas as pd  # noqa: E402

django.setup()

from core import views  # noqa: E402
from core.benchmark_catalog import BENCHMARKS  # noqa: E402
from core.capital_auth import DEMO_CAPITAL_BASE  # noqa: E402
from core.management.commands import stream_benchmarks  # noqa: E402


def candles(dates, closes):
    return pd.DataFrame({"close": closes}, index=pd.to_datetime(dates))


class TestBenchmarkData(unittest.TestCase):
    def test_baseline_uses_first_trading_day_in_anchor_week(self):
        frame = candles(["2025-08-29", "2025-09-02", "2026-09-25"], [90, 100, 125])
        command = stream_benchmarks.Command()
        with patch.object(stream_benchmarks, "_load_candles_cache", return_value=frame):
            self.assertEqual(command._load_base_price("INDY"), 100)

    def test_recent_history_does_not_become_a_september_2025_baseline(self):
        command = stream_benchmarks.Command()
        for dates, prices in (
            (["2026-06-23", "2026-09-25"], [100, 125]),
            (["2025-08-29"], [100]),
            (["2025-09-02"], [float("nan")]),
            (["2025-09-02"], [0]),
        ):
            with self.subTest(dates=dates, prices=prices):
                with patch.object(
                    stream_benchmarks,
                    "_load_candles_cache",
                    return_value=candles(dates, prices),
                ):
                    self.assertIsNone(command._load_base_price("NEW"))

    def test_fallback_omits_missing_history_and_uses_latest_close(self):
        frames = {
            "INDY": candles(["2025-09-02", "2026-09-25"], [100, 125]),
            "EWC": candles(["2026-06-23", "2026-09-25"], [100, 130]),
            "EWT": pd.DataFrame(),
        }
        with (
            patch.object(views, "BENCHMARKS", tuple((key, key) for key in frames)),
            patch.object(
                views, "_load_candles_cache", side_effect=lambda epic, _: frames[epic]
            ),
        ):
            rows = views._build_benchmark_ranking_from_candles(None)
        self.assertEqual(rows, [{"key": "INDY", "label": "INDY", "pct": 25.0}])

    def test_benchmark_auth_and_stream_endpoint_keep_configured_demo_feed(self):
        command = stream_benchmarks.Command()
        command.debug = False
        tokens = {"CST": "test", "X-SECURITY-TOKEN": "test"}
        response = Mock(status_code=200, ok=True)
        response.json.return_value = {"streamingHost": "wss://example.invalid"}
        with (
            patch.object(
                stream_benchmarks, "get_token_headers_with_retry", return_value=tokens
            ) as login,
            patch.object(stream_benchmarks, "CAPITAL_BASE", DEMO_CAPITAL_BASE),
            patch.object(
                stream_benchmarks.requests, "get", return_value=response
            ) as get,
        ):
            self.assertEqual(command._login_tokens(), tokens)
            self.assertEqual(
                command._get_stream_endpoint(tokens), "wss://example.invalid/connect"
            )
        login.assert_called_once_with(debug=False, retries=3, base_delay=0.7)
        self.assertEqual(get.call_args.args[0], f"{DEMO_CAPITAL_BASE}/api/v1/session")

    def test_history_bootstrap_retries_rate_limit_then_seeds_and_reuses_cache(self):
        command = stream_benchmarks.Command()
        command.debug = False
        command._tokens = {"CST": "test", "X-SECURITY-TOKEN": "test"}
        command._benchmarks = ["INDY"]
        command._bench_by_epic = {"INDY": {"epic": "INDY"}}
        command._base_prices = {}
        command._bench_pcts = {}
        command._queue_publish = Mock()
        response = Mock(status_code=200)
        response.json.return_value = {"prices": []}
        frame = candles(["2025-09-02", "2026-09-25"], [100, 125])
        with (
            patch.object(
                stream_benchmarks.requests,
                "get",
                side_effect=[Mock(status_code=429), response],
            ) as get,
            patch.object(stream_benchmarks, "datetime", wraps=datetime) as clock,
            patch.object(stream_benchmarks, "CAPITAL_BASE", DEMO_CAPITAL_BASE),
            patch.object(stream_benchmarks.time, "sleep"),
            patch.object(stream_benchmarks, "_parse_prices_to_df", return_value=frame),
            patch.object(stream_benchmarks, "_save_candles_cache") as save,
            patch.object(stream_benchmarks, "_load_candles_cache", return_value=frame),
        ):
            clock.now.return_value = datetime(2026, 9, 28, tzinfo=timezone.utc)
            command._bootstrap_missing_history()
            command._bootstrap_missing_history()
        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            get.call_args.args[0], f"{DEMO_CAPITAL_BASE}/api/v1/prices/INDY"
        )
        self.assertEqual(get.call_args.kwargs["params"]["from"], "2025-09-01T00:00:00")
        save.assert_called_once_with("INDY", frame, "DAY", debug=False)
        self.assertEqual(command._base_prices, {"INDY": 100})
        self.assertEqual(command._bench_pcts, {"INDY": 25.0})
        command._queue_publish.assert_called_once_with(force=True)

    @unittest.skipUnless(
        shutil.which("node"), "Node is required to check browser polling"
    )
    def test_browser_polling_keeps_entire_catalog_and_skips_missing_values(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "static/js/app_main.js").read_text(encoding="utf-8")
        catalog_start = source.index("  const BENCHMARK_LABELS =")
        catalog_end = source.index("  let benchPollStarted", catalog_start)
        poll_start = source.index("        function startBenchmarkPolling()")
        poll_end = source.index("        function resolveOpenTradePrice", poll_start)
        program = (
            "const data = "
            + json.dumps({"benchmarkLabels": dict(BENCHMARKS)})
            + ";\n"
            + source[catalog_start:catalog_end]
            + """
let benchPollStarted = false;
let injectedBenchmarkRanking = [];
const benchmarkSnapshotUrl = '/api/live/benchmarks/';
const window = { fetch() {} };
let applyPayload;
function startSnapshotPolling(name, url, interval, callback) { applyPayload = callback; }
function renderBenchmarkComparison() {}
"""
            + source[poll_start:poll_end]
            + """
startBenchmarkPolling();
const payload = Object.keys(data.benchmarkLabels).map((key, i) => ({key, pct: i}));
applyPayload(payload.concat([{ key: 'UNKNOWN', pct: 42 }]));
const all = injectedBenchmarkRanking.map(row => row.key);
payload[0].pct = null;
applyPayload(payload);
console.log(JSON.stringify({all, withoutMissing: injectedBenchmarkRanking.map(row => row.key)}));
"""
        )
        result = subprocess.run(
            ["node", "-e", program], check=True, capture_output=True, text=True
        )
        output = json.loads(result.stdout)
        self.assertCountEqual(output["all"], dict(BENCHMARKS))
        self.assertCountEqual(output["withoutMissing"], dict(BENCHMARKS[1:]))


if __name__ == "__main__":
    unittest.main()
