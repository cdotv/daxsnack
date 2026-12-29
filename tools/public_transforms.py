"""Small public-only edits to shared sources. Never write into the source tree."""

import re
from functools import lru_cache

from tools.public_metadata import PublicMetadataError


def _replace(text, pattern, replacement, count=1):
    result, changes = re.subn(pattern, lambda _: replacement, text, flags=re.MULTILINE)
    if changes != count:
        raise PublicMetadataError(
            "Public substitution no longer matches reviewed source"
        )
    return result


def _broker(text):
    text = _replace(
        text,
        r"^def get_api_base\(\) -> str:",
        """def live_access_enabled() -> bool:
    return _truthy(config("CAPITAL_LIVE_ACCESS_ENABLED", default="false"))


def checked_base(base: str) -> str:
    base = base.rstrip("/")
    if base == DEMO_CAPITAL_BASE:
        return base
    if base == LIVE_CAPITAL_BASE and live_access_enabled():
        return base
    raise ValueError("Unapproved or disabled broker endpoint")


def get_api_base() -> str:
    return checked_base(_configured_base())


def _configured_base() -> str:""",
    )
    text = text.replace("default live URL", "default demo URL")
    text = _replace(
        text,
        r"    return now >= DUAL_TRADE_WRITE_START_UTC",
        "    return live_access_enabled() and now >= DUAL_TRADE_WRITE_START_UTC",
    )
    text = _replace(
        text,
        r'    return _truthy\(config\("CAPITAL_LIVE_NEW_TRADES_ENABLED".*',
        '    return live_access_enabled() and _truthy(config("CAPITAL_LIVE_NEW_TRADES_ENABLED", default="false"))',
    )
    for base in ("CAPITAL_BASE", "api_base"):
        # Insert at the start of each login, before sending credentials.
        marker = '    ident = config("CAPITAL_ID")'
        offset = text.index("def get_token_headers_for_base(")
        start, end = (0, offset) if base == "CAPITAL_BASE" else (offset, len(text))
        segment = _replace(
            text[start:end], re.escape(marker), f"    checked_base({base})\n" + marker
        )
        text = text[:start] + segment + text[end:]
    return text.replace(
        "json=payload, timeout=", "json=payload, allow_redirects=False, timeout="
    )


def _views(text):
    text = _replace(text, r'^        "/h[o]me/[^"]+",\n', "", 2)
    text = _replace(
        text,
        r'^    recipient = "[^"]+@[^"]+"',
        "    recipient = settings.CONTACT_EMAIL",
    )
    text = _replace(
        text,
        r"^    payload = _load_precomputed_home_payload\(\)",
        """    from core.site_profile import get_site_profile
    from core.setup_provider import load_home_payload

    provider = getattr(settings, "TRADING_SYSTEM_HOME_PAYLOAD_PROVIDER", "")
    payload = load_home_payload(request) if provider else _load_precomputed_home_payload()
    if provider:
        payload["acct_total_delta_pct"] = payload["account_total_delta_pct"]""",
    )
    text = _replace(
        text,
        r'^            "frontend_data": \{',
        """            "frontend_data": {
                "siteProfile": get_site_profile(),""",
    )
    return text.replace(
        "    benchmark_live = _load_benchmark_ranking_from_redis()",
        "    benchmark_live = None if provider else _load_benchmark_ranking_from_redis()",
        1,
    )


def _frontend(text):
    text = _replace(
        text,
        r"^        const OWNER = \{\n(?:          .*\n){3}        \};",
        """        const owner = (data.siteProfile || {}).owner || {};
        const OWNER = {
          name: escapeHtml(String(owner.name || '')),
          address: escapeHtml(String(owner.address || '')),
          email: escapeHtml(String(owner.email || ''))
        };""",
    )
    text = _replace(
        text,
        r"^          const v = document.cookie.match.*\n          return v .*",
        """          const prefix = name + '=';
          for (const pair of document.cookie.split(';')) {
            const item = pair.trim();
            if (item.startsWith(prefix)) return item.slice(prefix.length);
          }
          return '';""",
    )
    return text.replace("@beispiel.de", "@example.org")


def _operations(text):
    text = re.sub(
        r"/h[o]me/[^/\s]+/(?:[^/\s]+/git|[^/\s]+/daxsnack)", "/srv/daxsnack", text
    )
    text = re.sub(r"/h[o]me/[^/\s]+/[^/\s]+/venv", "/srv/daxsnack/venv", text)
    text = re.sub(r"/h[o]me/[^/\s]+/logs", "/srv/logs", text)
    text = re.sub(r"/h[o]me/[^/\s]+/\.local/state", "/srv/state", text)
    return text


@lru_cache(maxsize=256)
def _format_python(text):
    import black

    try:
        return black.format_file_contents(
            text,
            fast=False,
            mode=black.Mode(target_versions={black.TargetVersion.PY311}),
        )
    except black.NothingChanged:
        return text


def transform(path: str, content: bytes) -> bytes:
    if path.startswith("data/"):
        # Keep research relationships without linking to private Git objects.
        return re.sub(rb'("commit_sha"\s*:\s*)"[0-9a-f]{7,64}"', rb"\1null", content)
    text = content.decode("utf-8")
    if path == "terminal_log.txt":
        # Historical benchmark transcript. Remove prompts, session diagnostics,
        # developer paths and request URLs, preserving window and result rows.
        text = "\n".join(
            line
            for line in text.splitlines()
            if not re.search(
                r"@|/h[o]me/|https?://|token|session|cookie|headers?|authorization",
                line,
                re.I,
            )
        )
    elif path == "core/capital_auth.py":
        text = _broker(text)
    elif path == "core/broker_trade_service.py":
        # The low-level order API also accepts caller-supplied headers.
        text = _replace(
            text,
            r"    hdrs = dict\(headers or \{\}\)\n    if not hdrs:",
            """    from core.capital_auth import checked_base
    api_base = checked_base(api_base)
    hdrs = dict(headers or {})
    if not hdrs:""",
            3,
        )
        text = text.replace(
            "    api_base = checked_base(api_base)",
            """    api_base = checked_base(api_base)
    from core.capital_auth import LIVE_CAPITAL_BASE, live_new_trades_enabled
    if api_base == LIVE_CAPITAL_BASE and not live_new_trades_enabled():
        raise ValueError("New live orders disabled")""",
            1,
        )
    elif path in {
        "tests/test_broker_trade_service.py",
        "public_scaffold/tests/test_broker_trade_service.py",
    }:
        text = re.sub(
            r"https://(?:test\.example|broker\.example\.test|api-capital\.backend-capital\.com)",
            "https://demo-api-capital.backend-capital.com",
            text,
        )
    elif path == "tests/test_live_mirror_recovery.py":
        text = _replace(
            text,
            r"        self.addCleanup\(lambda: self.network.assert_not_called\(\)\)",
            """        self.addCleanup(lambda: self.network.assert_not_called())
        self.stack.enter_context(patch.dict("os.environ",CAPITAL_LIVE_ACCESS_ENABLED="true",CAPITAL_LIVE_NEW_TRADES_ENABLED="true"))""",
        )
    elif path == "core/management/commands/update_epics.py":
        text = text.replace(" - {getattr(r,'text','')}", "")
        text = text.replace(
            "timeout=30, **kwargs", "timeout=30, allow_redirects=False, **kwargs"
        )
    elif path == "core/views.py":
        text = _views(text)
    elif path == "static/js/app_main.js":
        text = _frontend(text)
    elif path == "core/management/commands/setup_of_the_day.py":
        text = _replace(
            text,
            r"    try:\n        home_root = [\s\S]*?\n    extra_roots =",
            "    extra_roots =",
        )
    elif path == "core/management/commands/update_version.py":
        text = _replace(text, r"""'\/home\/[^']+\.git'""", "str(settings.BASE_DIR)")
    elif path.startswith("templates/"):
        text = re.sub(
            r'<meta name="author" content="[^"]+"',
            '<meta name="author" content="{{ site_profile.owner.name }}"',
            text,
        )
        text = text.replace("style.min.css", "style.css").replace(
            "app_main.min.js", "app_main.js"
        )
    elif path.startswith("current_crontab_"):
        text = _operations(text)
        text = re.sub(r"^(?=[0-9*])", "# EXAMPLE ", text, flags=re.M)
        text = text.replace(
            "CAPITAL_LIVE_NEW_TRADES_ENABLED=true",
            "CAPITAL_LIVE_NEW_TRADES_ENABLED=false",
        )
    elif path in {"ops/logrotate.conf", "tests/test_operational_security.py"}:
        text = _operations(text)
    elif path == "tests/test_public_activity_feed.py":
        text = re.sub(r"/h[o]me/[^/]+/repos/", "/srv/repos/", text)
    elif path == "tests/test_frontend_security.py":
        text = text.replace("app_main.min.js", "app_main.js")
    elif path == "tests/test_capital_live_trade_switch.py":
        text = _replace(
            text,
            'with patch.object\\(capital_auth, "config", return_value="false"\\):',
            """with patch.object(capital_auth, "config", side_effect=lambda key, default=None: "true" if key == "CAPITAL_LIVE_ACCESS_ENABLED" else "false"):""",
        )
    elif path == "tests/test_mail_delivery_security.py":
        text = re.sub(
            r"[\w.+-]+@daxsnack\.com",
            lambda m: (
                "other@example.com"
                if "misaligned =" in text[: m.start()]
                else "mail@example.com"
            ),
            text,
        )
        text = text.replace("daxsnack.com", "example.com").replace(
            "    EMAIL_FROM_NAME=",
            '    SUBSCRIBER_LIST_ID="alerts <alerts.example.com>",\n    EMAIL_FROM_NAME=',
        )
        text = text.replace(
            '"DEBUG": "False",',
            '"DEBUG": "False", "EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",',
        )
    elif path == "tests/test_codex_continue.py":
        text = re.sub(r"[\w.+-]+@[\w.-]+\.[a-z]+", "operator@example.org", text)
    elif path == "tools/smtp_test.py":
        text = re.sub(
            r"^  python .*", "  python tools/smtp_test.py --tls", text, flags=re.M
        )
        text = re.sub(r'("EMAIL_HOST", )"[^"]+"', r'\1""', text)
        text = text.replace(
            "if not no_auth and user and password:",
            "if not no_auth and user and bool(password):",
        )
        text = text.replace(
            "server.set_debuglevel(1)", 'print("SMTP transcript suppressed")'
        )
        text = re.sub(r'^    print\(f"  (User|Pass|From|To):.*\n', "", text, flags=re.M)
        text = text.replace("traceback.print_exc()", 'print("SMTP operation failed")')
    elif path == "ops/codex_continue.md":
        text = re.sub(r"\bds[0-9]+\b", "the development host", text)
        text = re.sub(
            r"^git push \S+ master$", "git push your-remote master", text, flags=re.M
        )
    if path.startswith("core/"):
        text = text.replace("https://daxsnack.com", "https://example.com")
    if path in [
        "core/broker_trade_service.py",
        "tests/test_broker_trade_service.py",
        "tests/test_live_mirror_recovery.py",
        "core/management/commands/update_epics.py",
        "backtest_all.py",
        "config/devsettings.py",
        "core/benchmark_catalog.py",
        "core/capital_auth.py",
        "core/management/commands/auto_execute_setup.py",
        "core/management/commands/build_home_payload.py",
        "core/management/commands/daily_trade.py",
        "core/management/commands/place_extreme_stop.py",
        "core/management/commands/setup_of_the_day.py",
        "core/management/commands/stream_benchmarks.py",
        "core/management/commands/update_version.py",
        "core/management/commands/vse_exit_color_test.py",
        "core/management/commands/vse_gslo_compat.py",
        "core/metrics.py",
        "core/strategies/__init__.py",
        "core/strategies/atr_no_timer.py",
        "core/strategies/base.py",
        "core/strategies/entry_signals.py",
        "core/strategies/entry_signals_atr.py",
        "core/strategies/entry_signals_rsi.py",
        "core/strategies/multi_day_atr.py",
        "core/strategies/multi_day_hold.py",
        "core/strategies/one_day_hold.py",
        "core/strategies/vse_deterministic_filters.py",
        "core/strategies/wireups.py",
        "core/views.py",
        "tests/test_benchmark_data.py",
        "tests/test_benchmark_visibility.py",
        "tests/test_capital_live_trade_switch.py",
        "tests/test_live_metric_display.py",
        "tests/test_live_snapshot_endpoints.py",
        "tests/test_mail_delivery_security.py",
        "tests/test_monitor_close_failure_notify.py",
        "tests/test_secret_key_security.py",
        "tests/test_strategy_metrics.py",
        "tests/test_stream_vse_trail_touch.py",
        "tests/test_subscription_token_security.py",
        "tests/test_theme_preferences.py",
        "tests/test_typography.py",
        "tests/test_version_display.py",
        "tests/test_vse_optimizer_fail_closed.py",
        "tools/check_static_delivery.py",
        "tools/live_account_monte_carlo_svg.py",
        "tools/process_limit_guard.py",
        "tools/smtp_test.py",
        "tools/timeout_notify.py",
        "tools/vse_check_filter_parity.py",
        "tools/vse_monte_carlo.py",
        "tools/vse_objective.py",
        "tools/vse_policy_support.py",
        "tools/vse_selection_support.py",
    ]:
        text = _format_python(text)
    return "\n".join(line.rstrip() for line in text.splitlines()).rstrip().encode() + (
        b"\n" if text.strip() else b""
    )
