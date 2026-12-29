"""Offline regression checks for file, command, URL and rendering boundaries."""

import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from core import broker_trade_service
from core.broker_url import broker_url
from core.capital_auth import DEMO_CAPITAL_BASE
from core.input_validation import ROOT, candle_root, data_file, instrument_code
from core.management.commands.setup_of_the_day import _remove_unsubscribe_paragraphs
from tools import (
    check_static_delivery,
    process_limit_guard,
    timeout_notify,
    candle_refresh,
    portfolio_compare,
    live_account_monte_carlo_svg as chart,
)
from tools import vse_build_instrument_gate as gate
from tools import vse_optimize_and_update as optimization


class FileBoundaries(unittest.TestCase):
    def test_allowed_data_paths(self):
        target = ROOT / "data" / "my run.json"
        self.assertEqual(data_file(target), str(target))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(data_file(root / "out.json"), str(root / "out.json"))
            for name in (
                "../private.json",
                "run.py",
                ".hidden.json",
                "dir/../out.json",
                "bad\\name.json",
            ):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    data_file(root / name)
            with self.assertRaises(ValueError):
                data_file(ROOT / "security" / "report.json")

    def test_unrelated_root_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work = base / "work"
            work.mkdir()
            external = base / "work-extra"
            external.mkdir()
            (external / "payload.json").write_text("{}")
            (work / "linked").symlink_to(external, target_is_directory=True)
            (work / "dangling.json").symlink_to(external / "missing.json")
            (work / "data").symlink_to(external, target_is_directory=True)
            with (
                patch("core.input_validation.ROOT", work),
                patch("tempfile.gettempdir", return_value=str(base / "empty")),
            ):
                for bad in [
                    work / "linked" / "payload.json",
                    work / "dangling.json",
                    external / "payload.json",
                ]:
                    with self.assertRaises(ValueError):
                        data_file(bad)
                with self.assertRaises(ValueError):
                    candle_root(str(work))
                with patch.dict(os.environ, DAXSNACK_DATA_ROOTS=str(external)):
                    self.assertEqual(
                        data_file(external / "out.json"), str(external / "out.json")
                    )

    def test_chart_validates_all_paths_before_loading(self):
        for flag, name in [
            ("--log", "../other.log"),
            ("--snapshot", "../account.json"),
            ("--json-out", "../export.json"),
            ("--svg-out", "../other.svg"),
        ]:
            with (
                self.subTest(flag=flag),
                patch.object(sys, "argv", ["chart", flag, name]),
                patch.object(chart, "_load_live_equity_from_log") as load_log,
                patch.object(chart, "_load_live_equity_series") as load_series,
            ):
                with self.assertRaises(ValueError):
                    chart.main()
                load_log.assert_not_called()
                load_series.assert_not_called()

    def test_chart_writes_confined_outputs_from_synthetic_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            history = root / "data.json"
            history.write_text(
                json.dumps(
                    [
                        {"ts": 1700000000 + day * 86400, "equity": 100 + (day % 5)}
                        for day in range(24)
                    ]
                )
            )
            flags = [
                "chart",
                "--log",
                "",
                "--snapshot",
                "",
                "--history",
                str(history),
                "--json-out",
                str(root / "output.json"),
                "--svg-out",
                str(root / "output.svg"),
                "--paths",
                "5",
                "--mc-summary-paths",
                "10",
            ]
            with patch.object(sys, "argv", flags):
                self.assertEqual(chart.main(), 0)
            self.assertEqual(
                json.loads((root / "output.json").read_text())["history_summary"][
                    "raw_points"
                ],
                24,
            )
            self.assertIn("<svg", (root / "output.svg").read_text())

    def test_restart_state_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "state.json")
            process_limit_guard._save_restart_state(out, {"last_restart_ts": 1})
            self.assertEqual(
                process_limit_guard._load_restart_state(out), {"last_restart_ts": 1}
            )
            self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)

    def test_new_optimizer_lock_is_owner_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "apply.lock")
            with patch.object(optimization, "APPLY_LOCK_PATH", path):
                with patch.object(optimization.os, "open", wraps=os.open) as op:
                    with optimization._apply_lock():
                        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                    self.assertEqual(op.call_args_list[0].args[2], 0o600)


class BrokerBoundary(unittest.TestCase):
    def test_urls_have_a_fixed_origin_and_single_segment(self):
        base = DEMO_CAPITAL_BASE
        self.assertEqual(
            broker_url(base + "/", "markets", "ABC.12"), base + "/api/v1/markets/ABC.12"
        )
        self.assertTrue(broker_url(base, "confirms", "R+7=").endswith("R%2B7%3D"))
        for part in ["..", "X/Y", "x%2Fy", "x?max=2", "x#tag", "x\\y", "--help", "\n"]:
            with self.subTest(value=part), self.assertRaises(ValueError):
                broker_url(base, "prices", part)
            with self.assertRaises(ValueError):
                instrument_code(part)
        for other in [base + ".invalid", base + "/path", "https://example.org"]:
            with self.assertRaises(ValueError):
                broker_url(other, "positions", "x")

    def test_reject_unknown_base_before_login_or_position_write(self):
        with (
            patch.object(broker_trade_service, "build_trade_headers") as login,
            patch.object(broker_trade_service.requests, "post") as send,
        ):
            with self.assertRaises(ValueError):
                broker_trade_service.submit_open_order("https://example.org", {})
            login.assert_not_called()
            send.assert_not_called()

    def test_candle_input_cannot_change_price_destination(self):
        from core.management.commands import fetch_candles as candles

        with patch.object(candles.requests, "get") as get:
            with self.assertRaises(ValueError):
                candles._fetch_intraday_candles_recent("X/Y", {})
            get.assert_not_called()
            get.return_value.status_code = 302
            with self.assertRaises(candles.requests.HTTPError):
                candles._fetch_intraday_candles_recent("GOLD", {})
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            self.assertEqual(
                get.call_args.args[0],
                broker_url(candles.CAPITAL_BASE, "prices", "GOLD"),
            )
            get.assert_called_once()

    def test_no_external_redirect_for_confirmation(self):
        with patch.object(broker_trade_service.requests, "get") as get:
            get.return_value.ok = False
            broker_trade_service.resolve_confirm(
                DEMO_CAPITAL_BASE, {}, {"dealReference": "abc"}, attempts=1
            )
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            get.reset_mock()
            with self.assertRaises(ValueError):
                broker_trade_service.resolve_confirm(
                    DEMO_CAPITAL_BASE, {}, {"dealReference": "../x"}, attempts=1
                )
            get.assert_not_called()


class CommandBoundaries(unittest.TestCase):
    def test_scheduler_uses_project_entry_points(self):
        args = [sys.executable, "manage.py", "fetch_candles", "--epic", "GOLD"]
        with (
            patch.object(timeout_notify, "_configured_job", return_value=None),
            patch("subprocess.Popen") as popen,
        ):
            _, payload = timeout_notify._start_job(args, str(ROOT))
            job = json.loads(payload)
            self.assertEqual(
                popen.call_args.args[0],
                [
                    sys.executable,
                    "-I",
                    str(ROOT / "tools" / "timeout_notify.py"),
                    "--run-project-job",
                ],
            )
            self.assertIs(popen.call_args.kwargs["stdin"], subprocess.PIPE)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            self.assertEqual(job[3:], args[3:])
            self.assertEqual(
                job[:3], [sys.executable, str(ROOT / "manage.py"), "fetch_candles"]
            )
            for unsafe in [
                ["sh", "-c", "date"],
                ["python", "-c", "pass"],
                ["python", "manage.py", "shell"],
                args + ["--settings=other"],
                args + ["--pythonpa=other"],
                args + ["--set"],
                args + ["x\ny"],
                args + ["../other"],
            ]:
                with self.assertRaises(ValueError):
                    timeout_notify._start_job(unsafe, str(ROOT))
            with self.assertRaises(ValueError):
                timeout_notify._start_job(args, str(ROOT.parent))
            popen.assert_called_once()

    def test_scheduler_child_rechecks_job_before_dispatch(self):
        for bad in [
            ["python", "manage.py", "shell"],
            ["python", "backtest_all.py", "--pythonpath=x"],
            {"command": []},
        ]:
            with (
                patch.object(sys, "stdin", io.StringIO(json.dumps(bad))),
                self.assertRaises(ValueError),
            ):
                timeout_notify._run_project_job()
        for args, module in [
            (["python", "manage.py", "fetch_candles", "--max", "3"], "manage"),
            (["python", "backtest_all.py", "--back", "300"], "backtest_all"),
        ]:
            with (
                patch.object(sys, "stdin", io.StringIO(json.dumps(args))),
                patch.object(sys, "argv", []),
                patch(module + ".main", return_value=None) as entry,
            ):
                self.assertEqual(timeout_notify._run_project_job(), 0)
                entry.assert_called_once_with()
                self.assertEqual(sys.argv, [str(ROOT / args[1]), *args[2:]])

    def test_custom_argv_requires_exact_private_configuration(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp)),
        ):
            out = Path(tmp) / ".config" / "daxsnack" / "timeout-jobs.json"
            out.parent.mkdir(parents=True)
            args = ["/usr/bin/true"]
            out.write_text(json.dumps([args]))
            out.chmod(0o600)
            with patch("subprocess.Popen") as popen:
                self.assertEqual(
                    timeout_notify._start_job(args, str(ROOT)),
                    (popen.return_value, None),
                )
                popen.assert_called_once_with(
                    args, cwd=str(ROOT), start_new_session=True
                )
            with self.assertRaises(ValueError):
                timeout_notify._start_job(args + ["extra"], str(ROOT))
            with (
                patch(
                    "os.fstat",
                    return_value=os.stat_result(
                        (stat.S_IFREG | 0o640, 0, 0, 0, os.getuid(), 0, 0, 0, 0, 0)
                    ),
                ),
                self.assertRaises(ValueError),
            ):
                timeout_notify._start_job(args, str(ROOT))

    def test_supervisor_selects_only_known_local_names(self):
        with patch("subprocess.run") as run:
            run.return_value.stdout = (
                "queue:worker STOPPED  ready\nweb RUNNING pid 42\n"
            )
            valid = ["queue:worker", "queue:*", "web"]
            self.assertEqual(process_limit_guard._supervisor_targets(valid), valid)
            with self.assertRaises(ValueError):
                process_limit_guard._supervisor_targets(["web", "absent"])
            for name in ["all", "web --help", "-x", "group:*\n"]:
                with self.assertRaises(ValueError):
                    process_limit_guard._supervisor_targets([name])
            self.assertTrue(
                all(
                    call.args[0] == ["supervisorctl", "status"]
                    for call in run.call_args_list
                )
            )

    def test_refresh_uses_separate_validated_data(self):
        from core.management.commands.fetch_candles import Command

        with patch("subprocess.run") as run:
            for code in ["--help", "A|B", "A B", "A\n", "A" * 129]:
                with self.assertRaises(ValueError):
                    candle_refresh.refresh_candles(code)
                with (
                    patch.object(sys, "stdin", io.StringIO(code)),
                    self.assertRaises(ValueError),
                ):
                    Command().handle(epic_stdin=True)
            run.assert_not_called()
            candle_refresh.refresh_candles(
                "GOLD", daily_max=9, include_hourly=True, hourly_days=7
            )
            self.assertEqual(
                run.call_args.args[0][2:],
                [
                    "fetch_candles",
                    "--epic-stdin",
                    "--max",
                    "9",
                    "--merge-today",
                    "--hourly",
                    "--hourly-days",
                    "7",
                ],
            )
            self.assertEqual(run.call_args.kwargs["input"], "GOLD")
            parser = Command().create_parser("manage.py", "fetch_candles")
            self.assertEqual(
                parser.parse_args(["--epic", "GOLD", "--epic", "SILVER"]).epic,
                ["GOLD", "SILVER"],
            )
            self.assertTrue(parser.parse_args(["--epic-stdin"]).epic_stdin)

    def test_portfolio_filter_is_input_not_options(self):
        from argparse import Namespace

        args = Namespace(
            universe="DE40|GOLD",
            grid_back=50,
            grid_forward=10,
            grid_risk_cap=0.1,
            grid_base_risk=0.01,
            grid_cash_per_trade=1,
            grid_max_concurrent_trades=3,
            grid_max_concurrent_crypto_trades=1,
        )
        with patch("subprocess.check_output", return_value="{}") as run:
            self.assertEqual(gate._run_portfolio_compare("data/gate.json", args), {})
            cmd = run.call_args.args[0]
            self.assertIn("--universe-stdin", cmd)
            self.assertNotIn(args.universe, " ".join(cmd))
            self.assertEqual(run.call_args.kwargs["input"], args.universe)
            with (
                patch.object(sys, "argv", cmd[1:]),
                patch.object(sys, "stdin", io.StringIO(args.universe)),
            ):
                self.assertEqual(portfolio_compare.parse_args().universe, args.universe)
            for value in ["--debug", "xx\n", "A" * 4097]:
                args.universe = value
                with self.assertRaises(ValueError):
                    gate._run_portfolio_compare("data/gate.json", args)
                with (
                    patch.object(sys, "argv", cmd[1:]),
                    patch.object(sys, "stdin", io.StringIO(value)),
                    self.assertRaises(ValueError),
                ):
                    portfolio_compare.parse_args()
            run.assert_called_once()

    def test_no_external_program_or_supervisor_flag(self):
        from argparse import Namespace

        with patch("subprocess.run") as run:
            with (
                patch.object(os.path, "samefile", side_effect=AssertionError),
                self.assertRaises(ValueError),
            ):
                check_static_delivery._run_collectstatic("/bin/sh")
            args = Namespace(
                restart_supervisor=["--help"], restart_state="", restart_cooldown_sec=0
            )
            with self.assertRaises(ValueError):
                process_limit_guard._maybe_restart_supervisor(args, "")
            run.assert_not_called()
            args.restart_supervisor = ["streams:*"]
            process_limit_guard._maybe_restart_supervisor(args, "")
            self.assertEqual(
                run.call_args.args[0], ["supervisorctl", "restart", "streams:*"]
            )


class RenderingBoundaries(unittest.TestCase):
    def test_plain_paragraph_cleanup(self):
        self.assertEqual(
            _remove_unsubscribe_paragraphs(
                "<p>Keep</p><p>To unsubscribe</p><P>Abmelden</P>"
            ),
            "<p>Keep</p>",
        )
        missing = "<p>" + ("unsubscribe " * 30000)
        self.assertEqual(_remove_unsubscribe_paragraphs(missing), missing)

    @unittest.skipUnless(shutil.which("node"), "Node required for digit renderer")
    def test_trade_updates_only_toggle_classes(self):
        script = (ROOT / "static/js/app_main.js").read_text()
        start = script.index("function updateRunningMetricValue(")
        end = script.index("function computeRunningRetInlineHtml(", start)
        handler = script[start:end]
        self.assertNotIn(".outerHTML", handler)
        js = (
            script[
                script.index("function benchmarkDigitTokens(") : script.index(
                    "function benchmarkValueMarkup("
                )
            ]
            + handler
            + r"""
const toggles = [];
const digits = [0,1].map(() => ({classList:{toggle:(key,flag) => toggles.push([key,flag])}}));
const value = {textContent:'12', querySelectorAll:() => digits};
const document = {createElement: () => ({textContent:'12', childNodes:[value], querySelector:() => value})};
const host = {textContent:'11',querySelector:() => ({textContent:'11'}),replaceChildren:()=>{}};
updateRunningMetricValue(host,'');
if (JSON.stringify(toggles)!==JSON.stringify([['is-changed',false],['is-changed',true]])) process.exit(1);
"""
        )
        subprocess.run(["node", "-e", js], check=True, capture_output=True, timeout=10)
