import os
import json
import math
import re
import concurrent.futures
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Iterable, Tuple

from core.broker_url import broker_url
import requests
from django.core.management.base import BaseCommand
from django.core.management import call_command
from django.conf import settings

from core.capital_auth import (
    get_token_headers,
    get_token_headers_with_retry,
    get_token_headers_with_retry_for_base,
    get_trade_write_targets,
    LIVE_CAPITAL_BASE,
    CAPITAL_BASE,
)
from core.broker_trade_service import (
    submit_close_order,
    submit_stop_update,
    build_trade_headers,
)
from core.mail_delivery import build_subscriber_message
from core.management.commands.execute_setup import (
    _fx_rate,  # currency conversion using Capital prices
    _compute_broker_stop_from_strategy,
    _extract_inst_ccy_and_multiplier,
    _get_market_meta,
    _normalize_ccy,
)
from core.metrics import update_instrument_stats
from core.subscription_tokens import build_unsubscribe_link
from core.management.commands.setup_of_the_day import (
    fetch_last_n_day_candles,
    _maybe_merge_partial_today,  # type: ignore
    _load_candles_cache,
    _strategy_param_overrides,
    _persist_gslo_min_stop_pct,
    _is_crypto_epic,
)

GSLO_EPS = 1e-6


def _canonical_epic(ep: Optional[str]) -> str:
    """Normalize epic symbols to a canonical form for matching.

    Handles common aliases so local ledger and broker payloads align.
    Example mappings:
      - XAU, XAUUSD -> GOLD
      - XAG, XAGUSD -> SILVER
      - USOIL, WTI, OIL -> OIL_CRUDE
    Falls back to uppercased input when no alias is known.
    """
    try:
        s = (ep or "").strip().upper()
        if not s:
            return ""
        aliases = {
            "XAU": "GOLD",
            "XAUUSD": "GOLD",
            "GOLD": "GOLD",
            "XAG": "SILVER",
            "XAGUSD": "SILVER",
            "SILVER": "SILVER",
            "USOIL": "OIL_CRUDE",
            "WTI": "OIL_CRUDE",
            "OIL": "OIL_CRUDE",
            "OIL_CRUDE": "OIL_CRUDE",
        }
        return aliases.get(s, s)
    except Exception:
        return (ep or "").strip().upper()


def _fmt_px(x: Any) -> str:
    try:
        if x is None:
            return "—"
        n = float(x)
        if not math.isfinite(n):
            return "—"
        s = f"{n:.4f}".rstrip("0").rstrip(".")
        return s or "0"
    except Exception:
        return "—"


def _now_minute_utc() -> int:
    now = datetime.utcnow().replace(tzinfo=timezone.utc)
    return now.hour * 60 + now.minute


def _parse_dt(s: Optional[str]) -> Optional[datetime]:
    if not s or not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _calc_days_since(
    df, i_entry: int, entry_dt: Optional[datetime], entry_index_found: bool
) -> int:
    try:
        days_since = int(len(df) - (int(i_entry) + 1))
        if days_since < 0:
            days_since = 0
    except Exception:
        days_since = 0
    if entry_dt is not None and not entry_index_found:
        try:
            last_dt = df.index[-1]
            if last_dt.tzinfo is None:
                last_dt = last_dt.tz_localize(timezone.utc)
            else:
                last_dt = last_dt.astimezone(timezone.utc)
            delta = (last_dt.date() - entry_dt.date()).days
            if isinstance(delta, int) and delta > days_since:
                days_since = delta
        except Exception:
            pass
    return days_since


def _refresh_gslo_min_stop(
    epic: Optional[str], headers: Dict[str, str], debug: bool = False
) -> Optional[float]:
    if not epic:
        return None
    try:
        r = requests.get(
            broker_url(CAPITAL_BASE, "markets", epic),
            headers=headers,
            allow_redirects=False,
            timeout=20,
        )
    except Exception:
        return None
    if not r.ok:
        return None
    try:
        j = r.json() or {}
    except Exception:
        return None
    inst = j.get("instrument") or {}
    if inst.get("guaranteedStopAllowed") is False:
        return None
    rules = j.get("dealingRules") or {}
    mg = rules.get("minGuaranteedStopDistance") or {}
    if not isinstance(mg, dict) or (mg.get("unit") or "").upper() != "PERCENTAGE":
        return None
    try:
        pct = float(mg.get("value"))
    except Exception:
        return None
    if not math.isfinite(pct) or pct <= 0:
        return None
    _persist_gslo_min_stop_pct(epic, pct)
    if debug:
        try:
            print(f"[DBG] GSLO refresh: {epic} min stop = {pct}%")
        except Exception:
            pass
    return float(pct)


def _compute_backtest_like_trailing_stop(
    df_slice,
    *,
    side: str,
    entry_price: Optional[float],
    base_stop: float,
    overrides: Dict[str, Any],
) -> float:
    """
    Mirror Volume Second Entry trailing-stop logic on a slice df_slice that
    starts at the entry candle and ends at the latest bar.

    This replicates the behaviour of core.strategies.volume_second_entry:
      • trailing_start_delay_bars
      • trailing_update_requires_full_body_and_entry_color
      • trailing_update_anchor_body
      • gslo_min_stop_pct clamping
      • use of previous bar's extreme (low_bid/high_ask) for ratcheting
    """
    try:
        n = len(df_slice) if df_slice is not None else 0
    except Exception:
        n = 0
    if n <= 0:
        return float(base_stop)

    try:
        direction = (
            1
            if str(side).strip().lower() == "long"
            else -1 if str(side).strip().lower() == "short" else 0
        )
    except Exception:
        direction = 0
    if direction == 0:
        return float(base_stop)

    # Extract arrays (fall back to close/open where needed)
    try:
        close = df_slice["close"].astype(float).values
    except Exception:
        return float(base_stop)
    try:
        open_ = df_slice["open"].astype(float).values
    except Exception:
        open_ = close
    try:
        low = df_slice["low"].astype(float).values
        high = df_slice["high"].astype(float).values
    except Exception:
        return float(base_stop)
    try:
        low_bid = (
            df_slice["low_bid"].astype(float).values
            if "low_bid" in df_slice.columns
            else low
        )
    except Exception:
        low_bid = low
    try:
        high_ask = (
            df_slice["high_ask"].astype(float).values
            if "high_ask" in df_slice.columns
            else high
        )
    except Exception:
        high_ask = high

    # Entry at index 0 in df_slice
    try:
        c0 = float(close[0])
        o0 = float(open_[0])
        entry_color_dir = 1 if (c0 > o0) else (-1 if (c0 < o0) else 0)
    except Exception:
        entry_color_dir = 0

    # Parameters from overrides
    try:
        delay = int(overrides.get("trailing_start_delay_bars", 0))
        if delay < 0:
            delay = 0
    except Exception:
        delay = 0
    use_body_color_gate = bool(
        overrides.get("trailing_update_requires_full_body_and_entry_color")
    )
    use_anchor_body_gate = (
        bool(overrides.get("trailing_update_anchor_body")) or use_body_color_gate
    )

    # GSLO min stop distance (absolute) derived from percentage override
    gslo_min_abs: Optional[float] = None
    try:
        val = overrides.get("gslo_min_stop_pct")
        if val is not None and entry_price is not None:
            pct = float(val)
            if math.isfinite(pct) and pct > 0:
                gslo_min_abs = float(entry_price) * (pct / 100.0)
            else:
                gslo_min_abs = None
    except Exception:
        gslo_min_abs = None

    stop_px = float(base_stop)
    stop_anchor_idx: Optional[int] = 0 if use_anchor_body_gate else None
    last_body_break_idx: Optional[int] = 0 if use_body_color_gate else None

    # Walk forward from the bar after entry, mirroring _run_trades
    for j in range(1, n):
        if (j - 0) < (1 + delay) or (j - 1) < 0:
            continue

        gate_ok = True

        # 1) Anchor-body gate (optional)
        if use_anchor_body_gate and stop_anchor_idx is not None:
            try:
                o_cur = float(open_[j])
                c_cur = float(close[j])
                o_anchor = float(open_[stop_anchor_idx])
                c_anchor = float(close[stop_anchor_idx])
                cur_min, cur_max = (min(o_cur, c_cur), max(o_cur, c_cur))
                anch_min, anch_max = (min(o_anchor, c_anchor), max(o_anchor, c_anchor))
                if direction > 0:
                    anchor_ok = cur_min > anch_max
                else:
                    anchor_ok = cur_max < anch_min
            except Exception:
                anchor_ok = False
            gate_ok = gate_ok and anchor_ok

        # 2) Previous-body + entry-color gate (optional)
        if use_body_color_gate:
            try:
                ref_idx = last_body_break_idx if last_body_break_idx is not None else 0
                ref_idx = int(ref_idx)
                if ref_idx >= j:
                    ref_idx = j - 1
                o_prev = float(open_[ref_idx])
                c_prev = float(close[ref_idx])
                o_cur = float(open_[j])
                c_cur = float(close[j])
                required_color = (
                    entry_color_dir
                    if entry_color_dir != 0
                    else (1 if direction > 0 else -1)
                )
                cur_color = 1 if (c_cur > o_cur) else (-1 if (c_cur < o_cur) else 0)
                color_ok = cur_color == required_color
                cur_min, cur_max = (min(o_cur, c_cur), max(o_cur, c_cur))
                ref_min, ref_max = (min(o_prev, c_prev), max(o_prev, c_prev))
                body_len = cur_max - cur_min
                if direction > 0:
                    thresh = ref_max - (0.1 * body_len)
                    body_above_prev = cur_min > thresh
                    prev_ok = bool(color_ok and body_above_prev)
                else:
                    thresh = ref_min + (0.1 * body_len)
                    body_below_prev = cur_max < thresh
                    prev_ok = bool(color_ok and body_below_prev)
            except Exception:
                prev_ok = False
            gate_ok = gate_ok and prev_ok
            if prev_ok:
                last_body_break_idx = int(j)

        if not gate_ok:
            continue

        # Ratchet using previous completed bar's extreme
        try:
            if direction > 0:
                stop_px = max(stop_px, float(low_bid[j - 1]))
            else:
                stop_px = min(stop_px, float(high_ask[j - 1]))
        except Exception:
            pass

        # Apply GSLO clamp if present
        if (
            gslo_min_abs is not None
            and math.isfinite(gslo_min_abs)
            and entry_price is not None
        ):
            try:
                if direction > 0:
                    limit = float(entry_price) - gslo_min_abs - GSLO_EPS
                    stop_px = min(stop_px, limit)
                else:
                    limit = float(entry_price) + gslo_min_abs + GSLO_EPS
                    stop_px = max(stop_px, limit)
            except Exception:
                pass

        # Move anchor to the previous bar when using anchor-body gate
        if use_anchor_body_gate:
            try:
                stop_anchor_idx = j - 1
            except Exception:
                stop_anchor_idx = stop_anchor_idx

    return float(stop_px)


class Command(BaseCommand):
    help = (
        "Monitor live 'Volume Second Entry' trades and close when exit criteria are met: "
        "(a) volume >= entry volume on a later candle, or (b) max 3 trading days holding, but only if PnL is positive."
    )
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--tolerance-minutes",
            type=int,
            default=5,
            help="Due window around the recorded check minute (UTC)",
        )
        parser.add_argument(
            "--force-all",
            action="store_true",
            help="Ignore due window; evaluate all open VSE trades",
        )
        parser.add_argument(
            "--pending-only",
            action="store_true",
            help="Only reconcile trades already marked as close_pending",
        )
        parser.add_argument(
            "--stop-only",
            action="store_true",
            help="Only check strategy_stop hits and close; skip other exit logic",
        )
        parser.add_argument(
            "--trail-only",
            action="store_true",
            help="Only check forced trail-touch hits and close; skip other exit logic",
        )
        parser.add_argument(
            "--force-close",
            action="store_true",
            help="Force-close matching open trades regardless of exit conditions; still records and notifies like normal exits",
        )
        parser.add_argument(
            "--epic",
            action="append",
            default=None,
            help=(
                "Filter to specific epic(s). You can repeat --epic multiple times "
                "or pass a comma/| separated list, e.g. --epic USCOCOA,COFFEEARABICA|US500"
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Do not submit close orders; print intended actions only",
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        tol = int(opts.get("tolerance_minutes") or 5)
        force_all = bool(opts.get("force_all"))
        stop_only = bool(opts.get("stop_only"))
        trail_only = bool(opts.get("trail_only"))
        force_close = bool(opts.get("force_close"))
        pending_only = bool(opts.get("pending_only"))
        if stop_only or trail_only:
            force_all = True
        if force_close:
            force_all = True
            try:
                prompt = (
                    "Force-close enabled. This will close matching trades and notify subscribers.\n"
                    "Type FORCE to continue: "
                )
                resp = input(prompt)
            except Exception:
                self.stdout.write(
                    self.style.WARNING("Force-close cancelled (no confirmation).")
                )
                return
            if str(resp or "").strip().upper() != "FORCE":
                self.stdout.write(
                    self.style.WARNING("Force-close cancelled (confirmation mismatch).")
                )
                return
        raw_epics = opts.get("epic")
        if isinstance(raw_epics, list):
            raw = ",".join([str(x) for x in raw_epics if x])
        else:
            raw = raw_epics or ""
        epic_terms = [
            t.strip().upper() for t in re.split(r"[|,]", raw) if t and t.strip()
        ]
        epic_filter: set[str] = set(_canonical_epic(t) for t in epic_terms)
        dry = bool(opts.get("dry_run"))
        debug = bool(opts.get("debug"))

        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        open_path = os.path.join(str(base_dir), "data", "open_trades.json")
        closed_path = os.path.join(str(base_dir), "data", "closed_trades.json")
        os.makedirs(os.path.dirname(open_path), exist_ok=True)

        # Load open trades
        if not os.path.exists(open_path):
            self.stdout.write(
                self.style.WARNING("No open trades file found; nothing to do.")
            )
            return
        try:
            with open(open_path, "r", encoding="utf-8") as f:
                open_trades = json.load(f) or []
            if not isinstance(open_trades, list):
                open_trades = []
        except Exception:
            open_trades = []

        if not open_trades:
            self.stdout.write(
                self.style.WARNING("No open trades recorded; nothing to do.")
            )
            return

        # Cache the original ledger by epic+direction so auto-heal can preserve
        # metadata (initial stop, trailing fields) when re-creating records
        ledger_by_key: dict[tuple[str, str], Dict[str, Any]] = {}
        try:
            for rec in open_trades:
                ep_l = _canonical_epic((rec or {}).get("epic"))
                dir_l = (rec or {}).get("direction")
                if not dir_l:
                    side_l = (rec or {}).get("side")
                    if isinstance(side_l, str):
                        sv = side_l.strip().lower()
                        dir_l = (
                            "BUY" if sv == "long" else "SELL" if sv == "short" else None
                        )
                if ep_l and dir_l:
                    ledger_by_key[(str(ep_l).upper(), str(dir_l).strip().upper())] = rec
        except Exception:
            ledger_by_key = {}

        def _merge_existing_metadata(
            rec_new: Dict[str, Any], ep_key: Optional[str], dir_key: Optional[str]
        ) -> None:
            """Carry over prior ledger metadata when auto-healing a broker-only position."""
            try:
                if not ep_key or not dir_key:
                    return
                prev = ledger_by_key.get(
                    (str(ep_key).upper(), str(dir_key).strip().upper())
                )
                if not prev:
                    return
                # If we are restoring a record that was already present locally,
                # use the prior record as the base so we don't lose fields (e.g. trailing)
                # when the monitor temporarily drops it.
                for k, v in prev.items():
                    rec_new.setdefault(k, v)
                # Preserve entry/size context when broker payload is sparse
                for fld in (
                    "entry_time_utc",
                    "entry_candle_ts_utc",
                    "entry_price_est",
                    "entry_volume",
                    "check_minute_utc",
                    "deal_reference",
                ):
                    if rec_new.get(fld) is None and prev.get(fld) is not None:
                        rec_new[fld] = prev.get(fld)
                # Keep original initial stop so UI labels remain correct
                if prev.get("initial_stop") is not None:
                    rec_new["initial_stop"] = prev.get("initial_stop")
                # Preserve strategy stop if recorded
                if prev.get("strategy_stop") is not None:
                    rec_new["strategy_stop"] = prev.get("strategy_stop")
                # Keep display stop and broker stop separation when previously available.
                if prev.get("stop") is not None:
                    rec_new["stop"] = prev.get("stop")
                if prev.get("broker_stop") is not None:
                    rec_new["broker_stop"] = prev.get("broker_stop")
                # Carry trailing metadata so pills/labels are not dropped until the next recompute
                for fld in (
                    "trailing_stop_recommended",
                    "trailing_reposition_required",
                    "trailing_last_updated",
                    "trailing_last_notified",
                ):
                    if prev.get(fld) is not None:
                        rec_new[fld] = prev.get(fld)
                # Carry trail-touch stream state so early-exit tracking survives auto-heal/restarts.
                for fld in (
                    "trail_touch_arm_r",
                    "trail_touch_giveback_r",
                    "trail_touch_r",
                    "trail_touch_best_favorable_r",
                    "trail_touch_armed",
                    "trail_touch_level",
                    "trail_touch_state_ts_utc",
                    "trail_touch_hit",
                    "trail_touch_hit_ts_utc",
                    "trail_touch_hit_px",
                    "trail_touch_hit_ts_ms",
                ):
                    if prev.get(fld) is not None:
                        rec_new[fld] = prev.get(fld)
                # Reuse risk sizing when available
                for fld in ("risk_pct", "risk_pct_initial"):
                    if rec_new.get(fld) is None and prev.get(fld) is not None:
                        rec_new[fld] = prev.get(fld)
            except Exception:
                pass

        # Attempt login once (with retry/backoff)
        try:
            headers = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception:
            try:
                headers = get_token_headers(debug=debug)
            except Exception as e:
                self.stderr.write(f"Login failed: {e}")
                return
        # Build authenticated headers (tokens + API key) for subsequent calls
        hdrs = dict(headers)
        try:
            from decouple import config as _dc

            api_key = _dc("CAPITAL_API_KEY", default=None)
            if api_key:
                hdrs["X-CAP-API-KEY"] = api_key
        except Exception:
            pass
        hdrs.setdefault("Accept", "application/json")
        hdrs.setdefault("Content-Type", "application/json")

        # Resolve account currency once and capture accountId for headers
        account_ccy = "EUR"
        try:
            r = requests.get(
                f"{CAPITAL_BASE}/api/v1/accounts",
                headers=hdrs,
                allow_redirects=False,
                timeout=20,
            )
            if r.ok:
                data = r.json() or {}
                accounts = data.get("accounts") if isinstance(data, dict) else data
                if isinstance(accounts, list) and accounts:
                    a0 = accounts[0] or {}
                    raw_ccy = a0.get("currency") or a0.get("currencyCode")
                    norm = _normalize_ccy(str(raw_ccy) if raw_ccy is not None else None)
                    if norm:
                        account_ccy = norm
                    try:
                        aid = a0.get("accountId")
                        if isinstance(aid, str) and aid:
                            hdrs["X-CAP-ACCOUNT-ID"] = aid
                    except Exception:
                        pass
        except Exception:
            pass

        # Best-effort account equity hint for risk_pct reconstruction (auto-heal)
        equity_hint = None
        try:
            snap_path = os.path.join(str(base_dir), "data", "account_snapshot.json")
            if os.path.exists(snap_path):
                with open(snap_path, "r", encoding="utf-8") as sf:
                    snap = json.load(sf) or {}
                eq = float(snap.get("equity"))
                if math.isfinite(eq) and eq > 0:
                    equity_hint = eq
        except Exception:
            equity_hint = None

        # Cache for instrument currency + multiplier
        _meta_ccy_cache: dict[str, tuple[Optional[str], float]] = {}

        def _parse_close_ts(val: Any) -> Optional[str]:
            """Parse a variety of timestamp representations into an ISO UTC string."""
            try:
                if val is None:
                    return None
                if isinstance(val, (int, float)):
                    ts_f = float(val)
                    if math.isnan(ts_f):
                        return None
                    # Heuristic: values > 1e12 likely milliseconds
                    if ts_f > 1e12:
                        ts_f = ts_f / 1000.0
                    dt = datetime.fromtimestamp(ts_f, tz=timezone.utc)
                    return dt.isoformat()
                if isinstance(val, str):
                    s = val.strip()
                    if not s:
                        return None
                    if s.endswith("Z"):
                        s = s.replace("Z", "+00:00")
                    try:
                        dt = datetime.fromisoformat(s)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        return dt.astimezone(timezone.utc).isoformat()
                    except Exception:
                        return None
            except Exception:
                return None
            return None

        def _recent_close_info(
            epic: str, direction: Optional[str] = None
        ) -> dict[str, Any]:
            """
            Best-effort fetch of the latest close level/PnL from broker history.
            Returns {'close_level': float|None, 'pnl': float|None, 'pnl_ccy': str|None, 'closed_at': str|None}
            """
            # Demo account: history endpoints are unavailable/empty, so return no data
            return {
                "close_level": None,
                "pnl": None,
                "pnl_ccy": None,
                "closed_at": None,
            }

        now_min = _now_minute_utc()

        def _risk_pct_from(entry_px, stop_px, size, equity, default=None):
            try:
                if entry_px is None or stop_px is None or size is None:
                    return default
                entry_f = float(entry_px)
                stop_f = float(stop_px)
                size_f = float(size)
                if not (
                    math.isfinite(entry_f)
                    and math.isfinite(stop_f)
                    and math.isfinite(size_f)
                ):
                    return default
                if size_f <= 0:
                    return default
                if (
                    equity is None
                    or not math.isfinite(float(equity))
                    or float(equity) <= 0
                ):
                    return default
                risk_amt = abs(entry_f - stop_f) * size_f
                if risk_amt <= 0:
                    return default
                val = risk_amt / float(equity)
                try:
                    if default is not None and val < float(default):
                        return float(default)
                except Exception:
                    pass
                return val
            except Exception:
                return default

        def _stopped_risk_pct(entry_px, stop_px, size, equity_val):
            eq_ref = equity_val if equity_val is not None else equity_hint
            return _risk_pct_from(entry_px, stop_px, size, eq_ref, default=None)

        live_trade_write_enabled = False
        try:
            targets = get_trade_write_targets()
            live_trade_write_enabled = any(
                (t or {}).get("name") == "live" for t in (targets or [])
            )
        except Exception:
            live_trade_write_enabled = False

        live_hdrs: Optional[Dict[str, str]] = None
        if live_trade_write_enabled:
            try:
                live_tokens = get_token_headers_with_retry_for_base(
                    LIVE_CAPITAL_BASE,
                    debug=debug,
                    retries=3,
                    base_delay=0.7,
                )
                live_hdrs = dict(live_tokens)
                try:
                    from decouple import config as _dc_live

                    api_key_live = _dc_live("CAPITAL_API_KEY", default=None)
                    if api_key_live:
                        live_hdrs["X-CAP-API-KEY"] = api_key_live
                except Exception:
                    pass
                live_hdrs.setdefault("Accept", "application/json")
                live_hdrs.setdefault("Content-Type", "application/json")
                try:
                    acct_live = requests.get(
                        f"{LIVE_CAPITAL_BASE}/api/v1/accounts",
                        headers=live_hdrs,
                        allow_redirects=False,
                        timeout=20,
                    )
                    if acct_live.ok:
                        data_live = acct_live.json() or {}
                        accs_live = (
                            data_live.get("accounts")
                            if isinstance(data_live, dict)
                            else None
                        )
                        if isinstance(accs_live, list) and accs_live:
                            aid_live = (accs_live[0] or {}).get("accountId")
                            if isinstance(aid_live, str) and aid_live:
                                live_hdrs["X-CAP-ACCOUNT-ID"] = aid_live
                except Exception:
                    pass
            except Exception as e:
                live_hdrs = None
                if debug:
                    try:
                        self.stdout.write(
                            self.style.WARNING(
                                f"[DBG] live login unavailable for reconciliation: {e}"
                            )
                        )
                    except Exception:
                        pass

        live_open_keys: Optional[set[tuple[str, str]]] = None
        live_open_map: Optional[dict[tuple[str, str], dict]] = None
        live_open_deal_ids: set[str] = set()

        def _refresh_live_open_snapshot() -> None:
            nonlocal live_open_keys, live_open_map, live_open_deal_ids
            live_open_keys = None
            live_open_map = None
            live_open_deal_ids = set()
            if not live_trade_write_enabled or not isinstance(live_hdrs, dict):
                return
            try:
                rr_live = requests.get(
                    f"{LIVE_CAPITAL_BASE}/api/v1/positions",
                    headers=live_hdrs,
                    allow_redirects=False,
                    timeout=20,
                )
                if not rr_live.ok:
                    return
                payload_live = None
                try:
                    payload_live = rr_live.json()
                except Exception:
                    payload_live = None
                items_live = []
                if isinstance(payload_live, dict):
                    items_live = (
                        payload_live.get("positions") or payload_live.get("list") or []
                    )
                elif isinstance(payload_live, list):
                    items_live = payload_live
                s_live: set[tuple[str, str]] = set()
                m_live: dict[tuple[str, str], dict] = {}
                d_live: set[str] = set()
                for it in items_live:
                    mkt = (it or {}).get("market") or {}
                    pos = (it or {}).get("position") or it or {}
                    ep2 = _canonical_epic(
                        mkt.get("epic") or pos.get("epic") or it.get("epic")
                    )
                    dir2 = (
                        (pos.get("direction") or it.get("direction") or "")
                        .strip()
                        .upper()
                    )
                    did2 = pos.get("dealId") or it.get("dealId")
                    if isinstance(did2, str) and did2:
                        d_live.add(did2)
                    if ep2 and dir2:
                        key = (str(ep2).upper(), dir2)
                        s_live.add(key)
                        m_live[key] = {"raw": it, "pos": pos, "mkt": mkt}
                live_open_keys = s_live
                live_open_map = m_live
                live_open_deal_ids = d_live
            except Exception:
                live_open_keys = None
                live_open_map = None
                live_open_deal_ids = set()

        _refresh_live_open_snapshot()

        def _live_position_open_for_record(
            rec_local: Dict[str, Any], direction_hint: Optional[str] = None
        ) -> Optional[bool]:
            """
            Return True/False when live snapshot is available, else None.
            """
            if live_open_keys is None:
                return None
            try:
                meta = self._get_live_account_meta(rec_local)
            except Exception:
                meta = None
            if isinstance(meta, dict) and meta.get("open_outcome_unknown"):
                # An empty snapshot cannot prove that an unconfirmed POST did
                # not open. Keep the record until reference reconciliation.
                return None
            deal_id = None
            if isinstance(meta, dict):
                did = meta.get("deal_id")
                if isinstance(did, str) and did:
                    deal_id = did
            if deal_id and deal_id in live_open_deal_ids:
                return True
            if deal_id:
                try:
                    live_hdrs = build_trade_headers(LIVE_CAPITAL_BASE, debug=debug)
                    payload, status = self._fetch_position_by_deal_id(
                        base_url=LIVE_CAPITAL_BASE,
                        headers=live_hdrs,
                        deal_id=deal_id,
                        account_name="live",
                    )
                    if isinstance(payload, dict):
                        return True
                    if status == "live_position_not_found":
                        return False
                    if status.startswith("live_position_lookup_"):
                        return None
                except Exception:
                    return None
            epic_local = _canonical_epic((rec_local or {}).get("epic"))
            if not epic_local:
                return False
            dir_local = (rec_local.get("direction") or "").strip().upper()
            if not dir_local:
                if isinstance(direction_hint, str) and direction_hint.strip():
                    dir_local = direction_hint.strip().upper()
                else:
                    side_local = (rec_local.get("side") or "").strip().lower()
                    if side_local == "long":
                        dir_local = "BUY"
                    elif side_local == "short":
                        dir_local = "SELL"
            if dir_local:
                return (str(epic_local).upper(), dir_local) in live_open_keys
            return any(
                k_epic == str(epic_local).upper() for (k_epic, _) in live_open_keys
            )

        remaining: List[Dict[str, Any]] = []
        closed_records: List[Dict[str, Any]] = []
        # Track epic+direction pairs we already attempted to close in this run so
        # the reverse reconciliation does not re-add them immediately.
        close_attempt_keys: set[tuple[str, str]] = set()

        # --- Pre-pass broker reconciliation ---------------------------------
        # If a record is in our open_trades but the broker no longer shows the
        # position as open, synthesize a close so we don't lose the event in
        # case a prior run crashed in the tiny window between file writes.
        broker_open_keys: Optional[set[tuple[str, str]]] = None
        broker_open_map: Optional[dict[tuple[str, str], dict]] = None
        try:
            rr = requests.get(
                f"{CAPITAL_BASE}/api/v1/positions",
                headers=hdrs,
                allow_redirects=False,
                timeout=20,
            )
            if rr.ok:
                payload = None
                try:
                    payload = rr.json()
                except Exception:
                    payload = None
                items = []
                if isinstance(payload, dict):
                    items = payload.get("positions") or payload.get("list") or []
                elif isinstance(payload, list):
                    items = payload
                s: set[tuple[str, str]] = set()
                m: dict[tuple[str, str], dict] = {}
                for it in items:
                    mkt = (it or {}).get("market") or {}
                    pos = (it or {}).get("position") or it or {}
                    ep2 = _canonical_epic(
                        mkt.get("epic") or pos.get("epic") or it.get("epic")
                    )
                    dir2 = (
                        (pos.get("direction") or it.get("direction") or "")
                        .strip()
                        .upper()
                    )
                    if ep2 and dir2:
                        key = (str(ep2).upper(), dir2)
                        s.add(key)
                        m[key] = {"raw": it, "pos": pos, "mkt": mkt}
                broker_open_keys = s
                broker_open_map = m
        except Exception:
            broker_open_keys = None
            broker_open_map = None

        # Early reverse reconciliation: add broker-open positions missing locally
        healed_pre = 0
        if broker_open_keys is not None:
            try:
                local_keys: set[tuple[str, str]] = set()
                for r in open_trades:
                    try:
                        ep = _canonical_epic((r or {}).get("epic"))
                        direction = (r or {}).get("direction")
                        if not direction:
                            side_val = (r or {}).get("side")
                            if isinstance(side_val, str):
                                sv = side_val.strip().lower()
                                direction = (
                                    "BUY"
                                    if sv == "long"
                                    else "SELL" if sv == "short" else None
                                )
                        if ep and direction:
                            local_keys.add((str(ep).upper(), str(direction).upper()))
                    except Exception:
                        continue
                missing_locally = [k for k in broker_open_keys if k not in local_keys]
                if epic_filter:
                    missing_locally = [
                        k
                        for k in missing_locally
                        if _canonical_epic(k[0]) in epic_filter
                    ]
                if missing_locally:
                    import time as _t

                    for ep, d in missing_locally:
                        try:
                            raw = (broker_open_map or {}).get((ep, d), {})
                            pos = (raw or {}).get("pos") or {}
                            mkt = (raw or {}).get("mkt") or {}
                            sz = (
                                pos.get("size")
                                or pos.get("dealSize")
                                or pos.get("quantity")
                            )
                            try:
                                q = float(sz) if sz is not None else None
                            except Exception:
                                q = None
                            deal_id = pos.get("dealId") or raw.get("dealId")
                            open_level = (
                                pos.get("openLevel")
                                or pos.get("level")
                                or pos.get("openPrice")
                                or pos.get("price")
                            )
                            stop_level_raw = (
                                pos.get("stopLevel")
                                or pos.get("stop")
                                or pos.get("guaranteedStopLevel")
                            )
                            stop_distance_raw = pos.get("stopDistance") or pos.get(
                                "guaranteedStopDistance"
                            )
                            stop_level = None
                            side_flag = (
                                "long"
                                if str(d).strip().upper() == "BUY"
                                else (
                                    "short"
                                    if str(d).strip().upper() == "SELL"
                                    else None
                                )
                            )
                            try:
                                sl = (
                                    float(stop_level_raw)
                                    if stop_level_raw is not None
                                    else None
                                )
                            except Exception:
                                sl = None
                            try:
                                ol = (
                                    float(open_level)
                                    if open_level is not None
                                    else None
                                )
                            except Exception:
                                ol = None
                            if sl is not None:
                                if ol is None:
                                    stop_level = sl
                                else:
                                    if side_flag == "long" and sl < ol:
                                        stop_level = sl
                                    elif side_flag == "short" and sl > ol:
                                        stop_level = sl
                                    else:
                                        stop_level = None
                            if stop_level is None:
                                try:
                                    sd = (
                                        float(stop_distance_raw)
                                        if stop_distance_raw is not None
                                        else None
                                    )
                                except Exception:
                                    sd = None
                                if (
                                    sd is not None
                                    and ol is not None
                                    and side_flag in ("long", "short")
                                ):
                                    stop_level = (
                                        (ol - sd) if side_flag == "long" else (ol + sd)
                                    )
                            entry_time_iso = None
                            entry_candle_iso = None
                            try:
                                raw_dt = (
                                    pos.get("createdDateUTC")
                                    or pos.get("createdDate")
                                    or pos.get("openDate")
                                    or pos.get("openTime")
                                    or pos.get("timestamp")
                                )
                                if isinstance(raw_dt, (int, float)):
                                    dt = datetime.fromtimestamp(
                                        float(raw_dt)
                                        / (1000.0 if float(raw_dt) > 1e12 else 1.0),
                                        tz=timezone.utc,
                                    )
                                    entry_time_iso = dt.isoformat()
                                elif isinstance(raw_dt, str) and raw_dt:
                                    s = raw_dt.strip()
                                    if "Z" in s or "+" in s or s.endswith("Z"):
                                        pass
                                    else:
                                        s += "+00:00"
                                    try:
                                        dt = datetime.fromisoformat(
                                            s.replace("Z", "+00:00")
                                        )
                                        if dt.tzinfo is None:
                                            dt = dt.replace(tzinfo=timezone.utc)
                                        entry_time_iso = dt.astimezone(
                                            timezone.utc
                                        ).isoformat()
                                    except Exception:
                                        entry_time_iso = None
                                if entry_time_iso:
                                    day = entry_time_iso.split("T")[0]
                                    entry_candle_iso = f"{day}T00:00:00+00:00"
                            except Exception:
                                entry_time_iso = None
                                entry_candle_iso = None

                            entry_px_fallback = None
                            entry_vol_fallback = None
                            try:
                                need_fallback = (
                                    (entry_time_iso is None)
                                    or (entry_candle_iso is None)
                                    or (open_level is None)
                                    or (entry_vol_fallback is None)
                                )
                                if need_fallback:
                                    df0 = fetch_last_n_day_candles(
                                        epic=str(ep).upper(),
                                        token_headers=headers,
                                        max_n=2,
                                        debug=False,
                                    )
                                    df0 = _maybe_merge_partial_today(
                                        df0,
                                        str(ep).upper(),
                                        headers,
                                        tz_name="UTC",
                                        intraday_resolution="HOUR",
                                        debug=False,
                                    )
                                    if df0 is not None and len(df0) > 0:
                                        idx0 = df0.index
                                        try:
                                            ts_last = (
                                                idx0[-1]
                                                .to_pydatetime()
                                                .astimezone(timezone.utc)
                                            )
                                        except Exception:
                                            ts_last = idx0[-1]
                                        day = str(ts_last).split("T")[0]
                                        if entry_time_iso is None:
                                            entry_time_iso = f"{day}T00:00:00+00:00"
                                        if entry_candle_iso is None:
                                            entry_candle_iso = f"{day}T00:00:00+00:00"
                                        try:
                                            entry_px_fallback = float(
                                                df0["close"].iloc[-1]
                                            )
                                        except Exception:
                                            entry_px_fallback = None
                                        try:
                                            entry_vol_fallback = float(
                                                df0["volume"].iloc[-1]
                                            )
                                        except Exception:
                                            entry_vol_fallback = None
                            except Exception:
                                entry_px_fallback = None
                                entry_vol_fallback = None

                            rec_rec = {
                                "id": deal_id or f"local-recover-{int(_t.time())}",
                                "source": "auto.heal",
                                "strategy": "Volume Second Entry",
                                "epic": _canonical_epic(str(ep)),
                                "instrument": {
                                    "epic": str(ep).upper(),
                                    "symbol": mkt.get("symbol") or mkt.get("name"),
                                    "name": mkt.get("name") or mkt.get("symbol"),
                                },
                                "direction": str(d).strip().upper(),
                                "side": side_flag,
                                "size": q if q is not None else 1.0,
                                "risk_pct": None,
                                "entry_time_utc": entry_time_iso
                                or datetime.utcnow()
                                .replace(tzinfo=timezone.utc)
                                .isoformat(),
                                "entry_candle_ts_utc": entry_candle_iso,
                                "entry_price_est": (
                                    float(open_level)
                                    if open_level is not None
                                    else (
                                        float(entry_px_fallback)
                                        if entry_px_fallback is not None
                                        else None
                                    )
                                ),
                                # Leave entry_volume unset so it can be backfilled from the
                                # entry-day candle during normal processing; using the
                                # latest candle volume here breaks vol-exit semantics.
                                "entry_volume": None,
                                "stop": (
                                    float(stop_level)
                                    if stop_level is not None
                                    else None
                                ),
                                "broker_stop": (
                                    float(stop_level)
                                    if stop_level is not None
                                    else None
                                ),
                                "initial_stop": (
                                    float(stop_level)
                                    if stop_level is not None
                                    else None
                                ),
                                "strategy_stop": (
                                    float(stop_level)
                                    if stop_level is not None
                                    else None
                                ),
                                "check_minute_utc": _now_minute_utc(),
                                "dry_run": False,
                                "recovered_broker_only": True,
                            }
                            # If we previously had this record locally, restore its richer
                            # context instead of relying solely on broker payload.
                            _merge_existing_metadata(
                                rec_rec,
                                _canonical_epic(str(ep)),
                                str(d).strip().upper(),
                            )
                            try:
                                if (
                                    rec_rec.get("strategy_stop") is None
                                    and rec_rec.get("initial_stop") is not None
                                ):
                                    rec_rec["strategy_stop"] = rec_rec.get(
                                        "initial_stop"
                                    )
                                if (
                                    rec_rec.get("initial_stop") is None
                                    and rec_rec.get("strategy_stop") is not None
                                ):
                                    rec_rec["initial_stop"] = rec_rec.get(
                                        "strategy_stop"
                                    )
                                if (
                                    rec_rec.get("stop") is None
                                    and rec_rec.get("initial_stop") is not None
                                ):
                                    rec_rec["stop"] = rec_rec.get("initial_stop")
                                if (
                                    rec_rec.get("broker_stop") is None
                                    and rec_rec.get("stop") is not None
                                ):
                                    rec_rec["broker_stop"] = rec_rec.get("stop")
                            except Exception:
                                pass
                            try:
                                rp = _risk_pct_from(
                                    rec_rec.get("entry_price_est"),
                                    rec_rec.get("initial_stop"),
                                    rec_rec.get("size"),
                                    equity_hint,
                                    default=0.01,
                                )
                                if rp is not None:
                                    rec_rec["risk_pct"] = float(rp)
                                    rec_rec["risk_pct_initial"] = float(rp)
                            except Exception:
                                pass
                            try:
                                if (
                                    rec_rec.get("risk_pct_initial") is None
                                    and rec_rec.get("risk_pct") is not None
                                ):
                                    rec_rec["risk_pct_initial"] = rec_rec.get(
                                        "risk_pct"
                                    )
                            except Exception:
                                pass
                            open_trades.append(rec_rec)
                            healed_pre += 1
                        except Exception:
                            continue
                if healed_pre:
                    try:
                        self.stdout.write(self.style.WARNING(f"Recovered {healed_pre} broker-only positions → appended into open_trades (pre-exit)"))  # type: ignore[attr-defined]
                    except Exception:
                        pass
            except Exception:
                pass

        # Recover broker-open positions that were wrongly moved to closed_trades by
        # list-endpoint false negatives. For known deal IDs, trust GET /positions/{dealId}.
        healed_direct = 0
        try:
            recent_closed: List[Dict[str, Any]] = []
            if os.path.exists(closed_path):
                try:
                    with open(closed_path, "r", encoding="utf-8") as cf:
                        loaded_closed = json.load(cf) or []
                    if isinstance(loaded_closed, list):
                        recent_closed = loaded_closed[-200:]
                except Exception:
                    recent_closed = []
            local_keys: set[tuple[str, str]] = set()
            for r in open_trades:
                try:
                    ep_l = _canonical_epic((r or {}).get("epic"))
                    dir_l = (r.get("direction") or "").strip().upper()
                    if not dir_l:
                        side_l = (r.get("side") or "").strip().lower()
                        dir_l = (
                            "BUY"
                            if side_l == "long"
                            else "SELL" if side_l == "short" else ""
                        )
                    if ep_l and dir_l:
                        local_keys.add((str(ep_l).upper(), dir_l))
                except Exception:
                    continue
            seen_recovered: set[tuple[str, str]] = set()
            close_cleanup_fields = {
                "closed_at_utc",
                "reason",
                "close_price_est",
                "pnl_estimate",
                "pnl_estimate_eur",
                "pnl_ccy",
                "equity_at_close",
                "notified",
                "ack",
                "demo_close_ack",
                "live_close_ack",
                "demo_close_status",
                "live_close_status",
                "demo_close_reason",
                "live_close_reason",
                "demo_closed_at_utc",
                "live_closed_at_utc",
                "demo_close_fill_price",
                "live_close_fill_price",
                "close_pending",
                "demo_close_pending",
                "live_close_pending",
                "pending_close_reason",
                "last_close_stage",
                "last_close_error",
                "last_live_close_error",
                "last_close_attempt_utc",
                "close_failure_notified_utc",
                "close_failure_notified_reason",
                "close_failure_notified_scope",
            }
            for rec_old in reversed(recent_closed):
                try:
                    if (rec_old.get("strategy") or "") != "Volume Second Entry":
                        continue
                    ep_r = _canonical_epic((rec_old or {}).get("epic"))
                    dir_r = (rec_old.get("direction") or "").strip().upper()
                    if not dir_r:
                        side_r = (rec_old.get("side") or "").strip().lower()
                        dir_r = (
                            "BUY"
                            if side_r == "long"
                            else "SELL" if side_r == "short" else ""
                        )
                    if not ep_r or not dir_r:
                        continue
                    key_r = (str(ep_r).upper(), dir_r)
                    if key_r in local_keys or key_r in seen_recovered:
                        continue
                    demo_did = rec_old.get("demo_deal_id") or rec_old.get("id")
                    live_did = rec_old.get("live_deal_id")
                    demo_payload = None
                    live_payload = None
                    if (
                        isinstance(demo_did, str)
                        and demo_did
                        and not demo_did.startswith("local-")
                    ):
                        demo_payload, _ = self._fetch_position_by_deal_id(
                            base_url=CAPITAL_BASE,
                            headers=hdrs,
                            deal_id=demo_did,
                            account_name="demo",
                        )
                    if (
                        isinstance(live_did, str)
                        and live_did
                        and isinstance(live_hdrs, dict)
                    ):
                        live_payload, _ = self._fetch_position_by_deal_id(
                            base_url=LIVE_CAPITAL_BASE,
                            headers=live_hdrs,
                            deal_id=live_did,
                            account_name="live",
                        )
                    if not isinstance(demo_payload, dict) and not isinstance(
                        live_payload, dict
                    ):
                        continue

                    recovered = dict(rec_old)
                    for fld in close_cleanup_fields:
                        recovered.pop(fld, None)
                    recovered["recovered_broker_only"] = True

                    chosen = (
                        demo_payload if isinstance(demo_payload, dict) else live_payload
                    )
                    pos = (chosen or {}).get("position") or chosen or {}
                    mkt = (chosen or {}).get("market") or {}
                    try:
                        q_open = (
                            pos.get("size")
                            or pos.get("dealSize")
                            or pos.get("quantity")
                        )
                        q_val = float(q_open) if q_open is not None else None
                    except Exception:
                        q_val = None
                    if (
                        isinstance(q_val, (int, float))
                        and math.isfinite(float(q_val))
                        and float(q_val) > 0
                    ):
                        recovered["size"] = float(q_val)
                    if isinstance(pos.get("level"), (int, float)) or isinstance(
                        pos.get("openLevel"), (int, float)
                    ):
                        try:
                            recovered["entry_price_est"] = float(
                                pos.get("level") or pos.get("openLevel")
                            )
                        except Exception:
                            pass
                    if isinstance(pos.get("stopLevel"), (int, float)) or isinstance(
                        pos.get("stop"), (int, float)
                    ):
                        try:
                            stop_val = float(pos.get("stopLevel") or pos.get("stop"))
                            recovered["stop"] = stop_val
                            recovered["broker_stop"] = stop_val
                        except Exception:
                            pass
                    try:
                        created_val = pos.get("createdDateUTC") or pos.get(
                            "createdDate"
                        )
                        ts_iso = _parse_close_ts(created_val)
                        if ts_iso:
                            recovered["entry_time_utc"] = ts_iso
                            recovered["entry_candle_ts_utc"] = (
                                f"{ts_iso.split('T')[0]}T00:00:00+00:00"
                            )
                    except Exception:
                        pass
                    if isinstance(mkt, dict) and mkt:
                        inst_rec = dict(recovered.get("instrument") or {})
                        inst_rec.setdefault("epic", str(ep_r).upper())
                        if mkt.get("instrumentName"):
                            inst_rec["name"] = mkt.get("instrumentName")
                        if mkt.get("symbol"):
                            inst_rec["symbol"] = mkt.get("symbol")
                        recovered["instrument"] = inst_rec
                    ledger_by_key[key_r] = recovered
                    open_trades.append(recovered)
                    local_keys.add(key_r)
                    seen_recovered.add(key_r)
                    healed_direct += 1
                except Exception:
                    continue
            if healed_direct:
                try:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Recovered {healed_direct} direct-deal broker-open positions from closed_trades"
                        )
                    )
                except Exception:
                    pass
        except Exception:
            pass

        # Ensure risk_pct is present for UI and preserve initial risk for trailing adjustments.
        try:
            for rec in open_trades:
                try:
                    if rec.get("risk_pct") is None:
                        rp = _risk_pct_from(
                            rec.get("entry_price_est"),
                            (
                                rec.get("initial_stop")
                                if rec.get("initial_stop") is not None
                                else rec.get("stop")
                            ),
                            rec.get("size"),
                            equity_hint,
                            default=0.01,
                        )
                        if rp is not None:
                            rec["risk_pct"] = float(rp)
                            if rec.get("risk_pct_initial") is None:
                                rec["risk_pct_initial"] = float(rp)
                    elif (
                        rec.get("risk_pct_initial") is None
                        and rec.get("initial_stop") is not None
                    ):
                        rp_init = _risk_pct_from(
                            rec.get("entry_price_est"),
                            rec.get("initial_stop"),
                            rec.get("size"),
                            equity_hint,
                            default=None,
                        )
                        if rp_init is not None:
                            rec["risk_pct_initial"] = float(rp_init)
                except Exception:
                    continue
        except Exception:
            pass

        skip_ids: set[str] = set()
        if broker_open_keys is not None:
            pre_closed: List[Dict[str, Any]] = []
            for rec in list(open_trades):
                try:
                    if (rec.get("strategy") or "") != "Volume Second Entry":
                        continue
                    if pending_only and not (
                        bool(rec.get("close_pending"))
                        or bool(rec.get("demo_close_pending"))
                        or bool(rec.get("live_close_pending"))
                        or bool(rec.get("demo_closed_at_utc"))
                        or bool(rec.get("live_closed_at_utc"))
                    ):
                        continue
                    epic = rec.get("epic")
                    side_local = (rec.get("side") or "").strip().lower()
                    direction = (rec.get("direction") or "").strip().upper()
                    if not direction:
                        if side_local == "long":
                            direction = "BUY"
                        elif side_local == "short":
                            direction = "SELL"
                    epic_key = _canonical_epic(epic)
                    if not epic_key:
                        continue
                    if direction:
                        still_open = (epic_key, direction) in broker_open_keys
                    else:
                        still_open = any(
                            k_epic == epic_key for (k_epic, _) in broker_open_keys
                        )
                    if not still_open:
                        did_pref = None
                        try:
                            did_pref = rec.get("demo_deal_id") or rec.get("id")
                        except Exception:
                            did_pref = None
                        if (
                            isinstance(did_pref, str)
                            and did_pref
                            and not did_pref.startswith("local-")
                        ):
                            payload_d, status_d = self._fetch_position_by_deal_id(
                                base_url=CAPITAL_BASE,
                                headers=hdrs,
                                deal_id=did_pref,
                                account_name="demo",
                            )
                            if isinstance(payload_d, dict):
                                still_open = True
                    if still_open:
                        continue  # still open at broker

                    # Double-check before treating as missing (guard against transient API hiccups)
                    try:
                        import time as _t

                        _t.sleep(0.3)
                        rr_ck = requests.get(
                            f"{CAPITAL_BASE}/api/v1/positions",
                            headers=hdrs,
                            allow_redirects=False,
                            timeout=20,
                        )
                        if rr_ck.ok:
                            payload_ck = None
                            try:
                                payload_ck = rr_ck.json()
                            except Exception:
                                payload_ck = None
                            items_ck = []
                            if isinstance(payload_ck, dict):
                                items_ck = (
                                    payload_ck.get("positions")
                                    or payload_ck.get("list")
                                    or []
                                )
                            elif isinstance(payload_ck, list):
                                items_ck = payload_ck
                            s2: set[tuple[str, str]] = set()
                            for it2 in items_ck:
                                mkt2 = (it2 or {}).get("market") or {}
                                pos2 = (it2 or {}).get("position") or it2 or {}
                                ep2 = _canonical_epic(
                                    mkt2.get("epic")
                                    or pos2.get("epic")
                                    or it2.get("epic")
                                )
                                dir2 = (
                                    (
                                        pos2.get("direction")
                                        or it2.get("direction")
                                        or ""
                                    )
                                    .strip()
                                    .upper()
                                )
                                if ep2 and dir2:
                                    s2.add((str(ep2).upper(), dir2))
                            present_after = False
                            if direction:
                                present_after = (epic_key, direction) in s2
                            else:
                                present_after = any(
                                    k_epic == epic_key for (k_epic, _) in s2
                                )
                            # Optional extra guard: if local record has a real dealId, ensure it's not present by id
                            if not present_after:
                                rid = rec.get("id")
                                if (
                                    isinstance(rid, str)
                                    and rid
                                    and not rid.startswith("local-")
                                ):
                                    for it2 in items_ck:
                                        pos2 = (it2 or {}).get("position") or it2 or {}
                                        did2 = pos2.get("dealId") or it2.get("dealId")
                                        if did2 and str(did2) == rid:
                                            present_after = True
                                            break
                            if present_after:
                                continue  # skip reconciliation; broker shows it open on re-check
                    except Exception:
                        pass

                    live_meta_pre = None
                    live_confirmed_closed = False
                    try:
                        live_meta_pre = self._get_live_account_meta(rec)
                    except Exception:
                        live_meta_pre = None
                    if isinstance(live_meta_pre, dict):
                        live_open_state = _live_position_open_for_record(
                            rec, direction_hint=direction
                        )
                        if live_open_state is not False:
                            # Do not remove a dual-account local record just because DEMO is
                            # gone. LIVE must be confirmed absent too, otherwise a failed
                            # mirror close can hide a real live position from the UI.
                            continue
                        live_confirmed_closed = True
                    pending_reason_override = str(
                        rec.get("pending_close_reason") or ""
                    ).strip()

                    # Missing at broker after re-check → reconstruct best-effort close record
                    df = fetch_last_n_day_candles(
                        epic=epic, token_headers=headers, max_n=20, debug=False
                    )
                    df = _maybe_merge_partial_today(
                        df,
                        epic,
                        headers,
                        tz_name="UTC",
                        intraday_resolution="HOUR",
                        debug=False,
                    )
                    # Ignore weekend stubs for non-crypto
                    try:
                        ep_up = (str(epic or "")).upper()
                        is_crypto = ep_up in {
                            "BTCUSD",
                            "BTCGBP",
                            "BTCEUR",
                            "ETHUSD",
                            "ETHGBP",
                            "ETHEUR",
                            "UNIUSD",
                            "DOGEUSD",
                            "DOTUSD",
                            "SOLUSD",
                            "XRPUSD",
                        }
                        if (not is_crypto) and (df is not None) and (len(df) > 0):
                            idx = df.index
                            if hasattr(idx, "weekday"):
                                df = df.loc[idx.weekday < 5].copy()
                    except Exception:
                        pass
                    if df is None or df.empty:
                        # Minimal broker-closed record
                        pre_closed.append(
                            {
                                "id": rec.get("id"),
                                "epic": epic,
                                "strategy": rec.get("strategy"),
                                "instrument": rec.get("instrument"),
                                "direction": direction,
                                "side": rec.get("side"),
                                "entry_time_utc": (
                                    rec.get("entry_time_utc")
                                    or rec.get("executed_at_utc")
                                    or rec.get("entry_candle_ts_utc")
                                ),
                                "closed_at_utc": datetime.utcnow()
                                .replace(tzinfo=timezone.utc)
                                .isoformat(),
                                "reason": pending_reason_override or "broker_closed",
                                "risk_pct": rec.get("risk_pct"),
                                "equity_at_entry": rec.get("equity_at_entry"),
                                "broker_accounts": rec.get("broker_accounts"),
                                "live_deal_id": rec.get("live_deal_id"),
                                "demo_deal_id": rec.get("demo_deal_id"),
                                "demo_close_status": rec.get("demo_close_status")
                                or "already_closed",
                                "live_close_status": (
                                    "already_closed"
                                    if live_confirmed_closed
                                    else rec.get("live_close_status")
                                ),
                                "demo_close_reason": rec.get("demo_close_reason")
                                or "demo_already_closed",
                                "live_close_reason": (
                                    "live_already_closed"
                                    if live_confirmed_closed
                                    else rec.get("live_close_reason")
                                ),
                                "demo_closed_at_utc": rec.get("demo_closed_at_utc"),
                                "live_closed_at_utc": (
                                    datetime.utcnow()
                                    .replace(tzinfo=timezone.utc)
                                    .isoformat()
                                    if live_confirmed_closed
                                    else rec.get("live_closed_at_utc")
                                ),
                                "last_live_close_error": rec.get(
                                    "last_live_close_error"
                                ),
                                "notified": False,
                            }
                        )
                        try:
                            ep_key = _canonical_epic(epic)
                            dir_key = (
                                (
                                    direction
                                    or (
                                        "BUY"
                                        if side_local == "long"
                                        else "SELL" if side_local == "short" else ""
                                    )
                                )
                                .strip()
                                .upper()
                            )
                            if ep_key and dir_key:
                                close_attempt_keys.add((str(ep_key).upper(), dir_key))
                        except Exception:
                            pass
                        fallback_dir = direction or (
                            "BUY"
                            if side_local == "long"
                            else "SELL" if side_local == "short" else ""
                        )
                        skip_ids.add(
                            str(
                                rec.get("id")
                                or (
                                    f"{epic}|{fallback_dir}"
                                    if fallback_dir
                                    else str(epic)
                                )
                            )
                        )
                        continue

                    # Locate entry index and fill missing entry fields
                    entry_dt = _parse_dt(rec.get("entry_candle_ts_utc")) or _parse_dt(
                        rec.get("entry_time_utc")
                    )
                    try:
                        idx = df.index
                        i_entry = None
                        entry_index_found = False
                        if entry_dt is not None:
                            for k in range(len(idx) - 1, -1, -1):
                                try:
                                    ts_k = (
                                        idx[k].tz_localize(timezone.utc)
                                        if idx[k].tzinfo is None
                                        else idx[k].astimezone(timezone.utc)
                                    )
                                except Exception:
                                    ts_k = idx[k]
                                if ts_k <= entry_dt:
                                    i_entry = k
                                    entry_index_found = True
                                    break
                        if i_entry is None:
                            i_entry = len(df) - 1
                    except Exception:
                        i_entry = len(df) - 1
                        entry_index_found = False

                    entry_price = rec.get("entry_price_est")
                    entry_vol = rec.get("entry_volume")
                    try:
                        if entry_price is None:
                            entry_price = float(df["close"].iloc[i_entry])
                    except Exception:
                        pass
                    try:
                        if entry_vol is None:
                            entry_vol = float(df["volume"].iloc[i_entry])
                    except Exception:
                        pass

                    # Latest references
                    try:
                        last_close = float(df["close"].iloc[-1])
                        last_vol = float(df["volume"].iloc[-1])
                    except Exception:
                        last_close = None
                        last_vol = None

                    side = (rec.get("side") or "").strip().lower()
                    stop = rec.get("broker_stop")
                    if stop is None:
                        stop = rec.get("stop")
                    try:
                        qty = float(rec.get("size") or 1.0)
                    except Exception:
                        qty = 1.0

                    # Determine stopped condition strictly after entry day
                    # Use side-aware bid/ask extremes when available (broker triggers on bid for longs, ask for shorts)
                    already_stopped = False
                    try:
                        if stop is not None and side in ("long", "short"):
                            sub = df.iloc[max(0, i_entry + 1) :]
                            if side == "long":
                                series = (
                                    sub["low_bid"]
                                    if "low_bid" in sub.columns
                                    else sub["low"]
                                )
                                already_stopped = bool(
                                    (series.astype(float) <= float(stop)).any()
                                )
                            else:
                                series = (
                                    sub["high_ask"]
                                    if "high_ask" in sub.columns
                                    else sub["high"]
                                )
                                already_stopped = bool(
                                    (series.astype(float) >= float(stop)).any()
                                )
                    except Exception:
                        already_stopped = False

                    # Compute vol/max-hold reasons (best-effort using latest cached bars)
                    ep_price = None
                    try:
                        ep_price = (
                            float(entry_price) if entry_price is not None else None
                        )
                    except Exception:
                        ep_price = None
                    pnl_pos = False
                    if ep_price is not None and last_close is not None:
                        pnl = (
                            (last_close - ep_price)
                            if side == "long"
                            else (ep_price - last_close)
                        )
                        pnl_pos = pnl > 0
                    days_since = _calc_days_since(
                        df, i_entry, entry_dt, entry_index_found
                    )
                    vol_exit = False
                    max_hold_exit = False
                    try:
                        ov = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                        mh = int(ov.get("max_hold_days", 3))
                        if mh <= 0:
                            mh = 3
                    except Exception:
                        mh = 3
                    if days_since >= 1 and pnl_pos and last_vol is not None:
                        try:
                            ov = (
                                _strategy_param_overrides(
                                    "Volume Second Entry", epic=epic, symbol=None
                                )
                                or {}
                            )
                        except Exception:
                            ov = {}
                        mode = str(ov.get("vol_exit_mode", "entry")).strip().lower()
                        try:
                            vfac = float(ov.get("vol_exit_factor", 1.0))
                            if not (vfac > 0):
                                vfac = 1.0
                        except Exception:
                            vfac = 1.0
                        if mode == "avg20":
                            try:
                                trail = (
                                    df["volume"]
                                    .astype(float)
                                    .rolling(window=20, min_periods=1)
                                    .mean()
                                    .shift(1)
                                )
                                base = (
                                    float(trail.iloc[-1]) if trail is not None else None
                                )
                            except Exception:
                                base = None
                            if base is not None and base > 0:
                                vol_exit = float(last_vol) >= base * vfac
                        elif mode != "none":
                            if entry_vol is not None:
                                vol_exit = float(last_vol) >= float(entry_vol) * vfac
                    if days_since >= mh and pnl_pos:
                        max_hold_exit = True

                    # Pull latest broker close info (if any) to anchor price and PnL
                    close_info = _recent_close_info(epic, direction=direction or None)
                    close_est = close_info.get("close_level")
                    if close_est is None:
                        # Prefer the latest market close when broker does not report the fill.
                        # Only fall back to the recorded stop if we have no better price.
                        if last_close is not None:
                            close_est = last_close
                        else:
                            try:
                                stp_val = rec.get("stop")
                            except Exception:
                                stp_val = None
                            if isinstance(stp_val, (int, float)):
                                close_est = float(stp_val)

                    pnl_real = close_info.get("pnl")
                    pnl_ccy_real = close_info.get("pnl_ccy") or account_ccy
                    pnl_is_derived = False
                    inst_ccy = None
                    mult = 1.0
                    try:
                        if (
                            pnl_real is None
                            and ep_price is not None
                            and close_est is not None
                        ):
                            per_unit = (
                                (float(close_est) - float(ep_price))
                                if side == "long"
                                else (float(ep_price) - float(close_est))
                            )
                            pnl_real = per_unit * float(qty)
                            pnl_is_derived = True
                            try:
                                ep_up = str(epic or "").upper()
                                inst_ccy, mult = _meta_ccy_cache.get(ep_up, (None, 1.0))
                                if inst_ccy is None:
                                    mkt_meta = (
                                        _get_market_meta(ep_up, hdrs, debug=debug) or {}
                                    )
                                    inst_ccy, mult = _extract_inst_ccy_and_multiplier(
                                        mkt_meta
                                    )
                                    _meta_ccy_cache[ep_up] = (inst_ccy, mult)
                            except Exception:
                                inst_ccy = inst_ccy
                            if inst_ccy:
                                pnl_ccy_real = inst_ccy
                    except Exception:
                        pnl_real = pnl_real
                    pnl_eur = None
                    try:
                        if isinstance(pnl_real, (int, float)):
                            if pnl_is_derived:
                                fx = (
                                    _fx_rate(inst_ccy, account_ccy, hdrs, debug=debug)
                                    if inst_ccy
                                    else 1.0
                                )
                                mul = (
                                    float(mult)
                                    if isinstance(mult, (int, float))
                                    and float(mult) > 0
                                    else 1.0
                                )
                                pnl_eur = float(pnl_real) * float(mul) * float(fx)
                            elif (
                                pnl_ccy_real
                                and str(pnl_ccy_real).upper()
                                != str(account_ccy).upper()
                            ):
                                fx = _fx_rate(
                                    str(pnl_ccy_real), account_ccy, hdrs, debug=debug
                                )
                                pnl_eur = float(pnl_real) * float(fx)
                            else:
                                pnl_eur = float(pnl_real)
                    except Exception:
                        pnl_eur = (
                            pnl_real if isinstance(pnl_real, (int, float)) else None
                        )

                    stop_hit_close = False
                    try:
                        if (
                            close_info.get("close_level") is not None
                            and stop is not None
                            and side in ("long", "short")
                        ):
                            if side == "long":
                                stop_hit_close = (
                                    float(close_est) <= float(stop) * 1.0005
                                )
                            else:
                                stop_hit_close = (
                                    float(close_est) >= float(stop) * 0.9995
                                )
                    except Exception:
                        stop_hit_close = False

                    pnl_nonpos = isinstance(pnl_real, (int, float)) and (pnl_real <= 0)
                    unknown_fill = (
                        close_info.get("close_level") is None
                        and close_info.get("pnl") is None
                    )
                    if unknown_fill:
                        reason = "broker_closed_unknown"
                    elif pnl_nonpos or stop_hit_close or already_stopped:
                        reason = "stopped"
                    elif vol_exit:
                        reason = "volume_exit"
                    elif max_hold_exit:
                        reason = "max_hold_positive"
                    else:
                        reason = "broker_closed"
                    if pending_reason_override:
                        reason = pending_reason_override

                    closed_ts_val = close_info.get("closed_at")
                    closed_ts = (
                        closed_ts_val
                        if closed_ts_val
                        else datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()
                    )
                    stopped_like = bool(
                        (reason == "stopped")
                        or (
                            reason == "broker_closed_unknown"
                            and (already_stopped or stop_hit_close or pnl_nonpos)
                        )
                    )
                    try:
                        if (
                            stopped_like
                            and stop is not None
                            and side in ("long", "short")
                        ):
                            close_est = float(stop)
                            if ep_price is not None:
                                per_unit = (
                                    (float(close_est) - float(ep_price))
                                    if side == "long"
                                    else (float(ep_price) - float(close_est))
                                )
                                pnl_real = per_unit * float(qty)
                                pnl_is_derived = True
                                try:
                                    if inst_ccy is None:
                                        ep_up = str(epic or "").upper()
                                        inst_ccy, mult = _meta_ccy_cache.get(
                                            ep_up, (None, 1.0)
                                        )
                                        if inst_ccy is None:
                                            mkt_meta = (
                                                _get_market_meta(
                                                    ep_up, hdrs, debug=debug
                                                )
                                                or {}
                                            )
                                            inst_ccy, mult = (
                                                _extract_inst_ccy_and_multiplier(
                                                    mkt_meta
                                                )
                                            )
                                            _meta_ccy_cache[ep_up] = (inst_ccy, mult)
                                except Exception:
                                    inst_ccy = inst_ccy
                                pnl_ccy_real = inst_ccy or account_ccy
                                fx = (
                                    _fx_rate(inst_ccy, account_ccy, hdrs, debug=debug)
                                    if inst_ccy
                                    else 1.0
                                )
                                mul = (
                                    float(mult)
                                    if isinstance(mult, (int, float))
                                    and float(mult) > 0
                                    else 1.0
                                )
                                pnl_eur = float(pnl_real) * float(mul) * float(fx)
                                pnl_nonpos = pnl_real <= 0
                    except Exception:
                        pass
                    risk_pct_close = rec.get("risk_pct")
                    try:
                        if (reason == "stopped") or (
                            reason == "broker_closed_unknown" and pnl_nonpos
                        ):
                            eq_val = rec.get("equity_at_entry")
                            if pnl_eur is not None and eq_val is not None:
                                eq_f = float(eq_val)
                                if math.isfinite(eq_f) and eq_f > 0:
                                    risk_pct_close = abs(float(pnl_eur)) / eq_f
                            else:
                                stop_for_risk = stop if stop is not None else close_est
                                rp = _stopped_risk_pct(
                                    entry_price,
                                    stop_for_risk,
                                    qty,
                                    rec.get("equity_at_entry"),
                                )
                                if rp is not None:
                                    risk_pct_close = float(rp)
                    except Exception:
                        pass

                    pre_closed.append(
                        {
                            "id": rec.get("id"),
                            "epic": epic,
                            "strategy": rec.get("strategy"),
                            "instrument": rec.get("instrument"),
                            "direction": direction,
                            "side": rec.get("side"),
                            "entry_time_utc": (
                                rec.get("entry_time_utc")
                                or rec.get("executed_at_utc")
                                or rec.get("entry_candle_ts_utc")
                            ),
                            "closed_at_utc": closed_ts,
                            "reason": reason,
                            "risk_pct": risk_pct_close,
                            "risk_pct_initial": rec.get("risk_pct_initial"),
                            "equity_at_entry": rec.get("equity_at_entry"),
                            "strategy_stop": rec.get("strategy_stop"),
                            "broker_stop": rec.get("broker_stop"),
                            "initial_stop": rec.get("initial_stop"),
                            "entry_price_est": entry_price,
                            "close_price_est": close_est,
                            "qty": float(qty),
                            "pnl_estimate": pnl_real,
                            "pnl_estimate_eur": pnl_eur,
                            "pnl_ccy": pnl_ccy_real or account_ccy,
                            "broker_accounts": rec.get("broker_accounts"),
                            "live_deal_id": rec.get("live_deal_id"),
                            "demo_deal_id": rec.get("demo_deal_id"),
                            "demo_close_ack": rec.get("demo_close_ack"),
                            "live_close_ack": rec.get("live_close_ack"),
                            "demo_close_status": rec.get("demo_close_status")
                            or "already_closed",
                            "live_close_status": (
                                "already_closed"
                                if live_confirmed_closed
                                else rec.get("live_close_status")
                            ),
                            "demo_close_reason": rec.get("demo_close_reason")
                            or "demo_already_closed",
                            "live_close_reason": (
                                "live_already_closed"
                                if live_confirmed_closed
                                else rec.get("live_close_reason")
                            ),
                            "demo_closed_at_utc": rec.get("demo_closed_at_utc")
                            or closed_ts,
                            "live_closed_at_utc": (
                                closed_ts
                                if live_confirmed_closed
                                else rec.get("live_closed_at_utc")
                            ),
                            "demo_close_fill_price": rec.get("demo_close_fill_price"),
                            "live_close_fill_price": rec.get("live_close_fill_price"),
                            "last_live_close_error": rec.get("last_live_close_error"),
                            "notified": False,
                        }
                    )
                    try:
                        ep_key = _canonical_epic(epic)
                        dir_key = (
                            (
                                direction
                                or (
                                    "BUY"
                                    if side == "long"
                                    else "SELL" if side == "short" else ""
                                )
                            )
                            .strip()
                            .upper()
                        )
                        if ep_key and dir_key:
                            close_attempt_keys.add((str(ep_key).upper(), dir_key))
                    except Exception:
                        pass
                    fallback_dir = direction or (
                        "BUY" if side == "long" else "SELL" if side == "short" else ""
                    )
                    skip_ids.add(
                        str(
                            rec.get("id")
                            or (f"{epic}|{fallback_dir}" if fallback_dir else str(epic))
                        )
                    )
                except Exception:
                    continue

            if pre_closed:
                try:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Reconciled {len(pre_closed)} broker-closed positions → will append to closed_trades"
                        )
                    )
                except Exception:
                    pass
                closed_records.extend(pre_closed)

        for rec in open_trades:
            try:
                # Skip records already reconciled as closed above
                dir_key = (rec.get("direction") or "").strip().upper()
                if not dir_key:
                    side_key = (rec.get("side") or "").strip().lower()
                    if side_key == "long":
                        dir_key = "BUY"
                    elif side_key == "short":
                        dir_key = "SELL"
                base_epic = rec.get("epic")
                if dir_key:
                    k_rec = str(rec.get("id") or f"{base_epic}|{dir_key}")
                else:
                    k_rec = str(rec.get("id") or f"{base_epic}")
                if k_rec in skip_ids:
                    continue
                if (rec.get("strategy") or "") != "Volume Second Entry":
                    remaining.append(rec)
                    continue
                epic = rec.get("epic")
                if epic_filter and (
                    _canonical_epic(str(epic or "")) not in epic_filter
                ):
                    remaining.append(rec)
                    continue

                pending_close_retry = (
                    bool(rec.get("close_pending"))
                    or bool(rec.get("demo_close_pending"))
                    or bool(rec.get("live_close_pending"))
                    or bool(rec.get("demo_closed_at_utc"))
                    or bool(rec.get("live_closed_at_utc"))
                )
                pending_live_retry = bool(rec.get("demo_closed_at_utc")) or bool(
                    rec.get("live_close_pending")
                )
                if pending_only and not pending_close_retry:
                    remaining.append(rec)
                    continue

                # Due window check
                if (not force_all) and (not pending_close_retry):
                    cm = rec.get("check_minute_utc")
                    try:
                        cm = int(cm)
                    except Exception:
                        cm = None
                    if cm is None:
                        remaining.append(rec)
                        continue
                    diff = abs(now_min - cm)
                    # Allow wrap-around (e.g., 1439->0)
                    diff = min(diff, 1440 - diff)
                    if diff > tol:
                        remaining.append(rec)
                        continue

                # Pull fresh daily bars and merge partial today for a time-aligned view (use UTC)
                df = None
                try:
                    df = fetch_last_n_day_candles(
                        epic=epic, token_headers=headers, max_n=20, debug=debug
                    )
                    df = _maybe_merge_partial_today(
                        df,
                        epic,
                        headers,
                        tz_name="UTC",  # align day boundary with UTC
                        intraday_resolution="HOUR",
                        debug=debug,
                    )
                except Exception as e:
                    df = None
                    if debug:
                        try:
                            self.stderr.write(
                                f"{epic}: daily fetch failed, will try cache: {e}"
                            )
                        except Exception:
                            pass
                # Align with daily selector: optionally ignore weekend stubs
                try:
                    ep_up = (str(epic or "")).upper()
                    is_crypto = ep_up in {
                        "BTCUSD",
                        "BTCGBP",
                        "BTCEUR",
                        "ETHUSD",
                        "ETHGBP",
                        "ETHEUR",
                        "UNIUSD",
                        "DOGEUSD",
                        "DOTUSD",
                        "SOLUSD",
                        "XRPUSD",
                    }
                except Exception:
                    is_crypto = False
                try:
                    ov_skip = (
                        _strategy_param_overrides(
                            "Volume Second Entry", epic=epic, symbol=None
                        )
                        or {}
                    )
                    default_skip = False if is_crypto else True
                    skip_weekends_flag = bool(
                        ov_skip.get("skip_weekends", default_skip)
                    )
                except Exception:
                    skip_weekends_flag = False if is_crypto else True
                try:
                    if df is not None and len(df) > 0:
                        idx = df.index
                        if hasattr(idx, "weekday"):
                            if (not is_crypto) or skip_weekends_flag:
                                df = df.loc[idx.weekday < 5].copy()
                except Exception:
                    pass

                cache_df = None
                try:
                    cache_df = _load_candles_cache(epic, "DAY")  # type: ignore[arg-type]
                except Exception:
                    cache_df = None
                if cache_df is not None and not cache_df.empty:
                    try:
                        idx_cache = cache_df.index
                        if hasattr(idx_cache, "weekday"):
                            if (not is_crypto) or skip_weekends_flag:
                                cache_df = cache_df.loc[idx_cache.weekday < 5].copy()
                    except Exception:
                        pass

                try:
                    live_last = (
                        df.index[-1].date() if df is not None and len(df) > 0 else None
                    )
                except Exception:
                    live_last = None
                try:
                    cache_last = (
                        cache_df.index[-1].date()
                        if cache_df is not None and len(cache_df) > 0
                        else None
                    )
                except Exception:
                    cache_last = None

                if live_last is None or (
                    cache_last is not None and cache_last > live_last
                ):
                    if cache_df is not None and not cache_df.empty:
                        df = cache_df
                        if debug:
                            try:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"{epic}: using cached candles (cache_last={cache_last}, live_last={live_last})"
                                    )
                                )
                            except Exception:
                                pass

                if df is None or df.empty:
                    remaining.append(rec)
                    continue

                # Resolve entry context
                entry_dt = _parse_dt(rec.get("entry_candle_ts_utc")) or _parse_dt(
                    rec.get("entry_time_utc")
                )
                entry_price = rec.get("entry_price_est")
                entry_vol = rec.get("entry_volume")
                side = (rec.get("side") or "").strip().lower()
                direction = (rec.get("direction") or "").strip().upper()
                if not direction:
                    if side == "long":
                        direction = "BUY"
                    elif side == "short":
                        direction = "SELL"
                stop = rec.get("broker_stop")
                if stop is None:
                    stop = rec.get("stop")
                try:
                    qty = float(rec.get("size") or 1.0)
                except Exception:
                    qty = 1.0

                # Find entry index position in daily frame
                idx = df.index
                i_entry = None
                entry_index_found = False
                if entry_dt is not None:
                    # find last daily row with ts <= entry_dt
                    for k in range(len(idx) - 1, -1, -1):
                        try:
                            if idx[k].tzinfo is None:
                                ts_k = idx[k].tz_localize(timezone.utc)
                            else:
                                ts_k = idx[k].astimezone(timezone.utc)
                        except Exception:
                            ts_k = idx[k]
                        if ts_k <= entry_dt:
                            i_entry = k
                            entry_index_found = True
                            break
                if i_entry is None:
                    i_entry = len(df) - 1

                # Fill missing entry references from df if needed
                # If we could infer missing entry references from df, persist them back
                try:
                    if entry_price is None:
                        entry_price = float(df["close"].iloc[i_entry])
                        rec["entry_price_est"] = float(entry_price)
                except Exception:
                    pass
                try:
                    is_auto_heal = bool(rec.get("recovered_broker_only")) or (
                        str(rec.get("source") or "") == "auto.heal"
                    )
                except Exception:
                    is_auto_heal = False
                try:
                    if entry_vol is None:
                        entry_vol = float(df["volume"].iloc[i_entry])
                        rec["entry_volume"] = float(entry_vol)
                    elif is_auto_heal and entry_index_found:
                        # Auto-heal sometimes restores an incorrect entry_volume (e.g. using the
                        # latest candle volume). Force it back to the entry-day candle volume so
                        # delayed volume exits can mature correctly.
                        entry_vol = float(df["volume"].iloc[i_entry])
                        rec["entry_volume"] = float(entry_vol)
                except Exception:
                    pass
                try:
                    if (rec.get("entry_candle_ts_utc") is None) and (
                        i_entry is not None
                    ):
                        ts_entry = df.index[i_entry]
                        try:
                            ts_entry = ts_entry.to_pydatetime().astimezone(timezone.utc)
                        except Exception:
                            pass
                        rec["entry_candle_ts_utc"] = str(ts_entry.isoformat())
                except Exception:
                    pass
                try:
                    if rec.get("strategy_stop") is None:
                        if rec.get("initial_stop") is not None:
                            rec["strategy_stop"] = rec.get("initial_stop")
                        elif rec.get("stop") is not None:
                            rec["strategy_stop"] = rec.get("stop")
                except Exception:
                    pass
                try:
                    # Keep a dedicated broker-stop field for GSLO updates/reconciliation.
                    if rec.get("broker_stop") is None and rec.get("stop") is not None:
                        rec["broker_stop"] = rec.get("stop")
                except Exception:
                    pass

                # 1) Stop check: if already stopped, drop from open set (do not close manually)
                #
                # Important: ignore the entry day to avoid false positives where an intraday
                # spike before the actual entry breached the stop. Only consider bars strictly
                # after the entry day.
                broker_says_open = False
                try:
                    if broker_open_keys is not None:
                        ep_key = _canonical_epic(epic)
                        dir_key = direction
                        if not dir_key:
                            if side == "long":
                                dir_key = "BUY"
                            elif side == "short":
                                dir_key = "SELL"
                        if ep_key:
                            if (
                                dir_key
                                and (str(ep_key).upper(), str(dir_key).upper())
                                in broker_open_keys
                            ):
                                broker_says_open = True
                            elif not dir_key:
                                broker_says_open = any(
                                    k_epic == str(ep_key).upper()
                                    for (k_epic, _) in broker_open_keys
                                )
                except Exception:
                    broker_says_open = False

                already_stopped = False
                try:
                    if (
                        (not broker_says_open)
                        and stop is not None
                        and side in ("long", "short")
                    ):
                        sub = df.iloc[max(0, i_entry + 1) :]
                        if side == "long":
                            series = (
                                sub["low_bid"]
                                if "low_bid" in sub.columns
                                else sub["low"]
                            )
                            already_stopped = bool(
                                (series.astype(float) <= float(stop)).any()
                            )
                        else:
                            series = (
                                sub["high_ask"]
                                if "high_ask" in sub.columns
                                else sub["high"]
                            )
                            already_stopped = bool(
                                (series.astype(float) >= float(stop)).any()
                            )
                    elif broker_says_open and debug:
                        try:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"[DBG] {epic} broker reports open; skipping local stop check"
                                )
                            )
                        except Exception:
                            pass
                except Exception:
                    already_stopped = False
                # Double-check with broker: if our local stop check says "stopped" but the
                # position still appears in broker open positions, treat as not stopped.
                if already_stopped:
                    try:
                        direction_up = (rec.get("direction") or "").strip().upper()
                        if not direction_up:
                            side_up = (rec.get("side") or "").strip().lower()
                            if side_up == "long":
                                direction_up = "BUY"
                            elif side_up == "short":
                                direction_up = "SELL"
                        # Prefer the existing broker snapshot if available (avoid an extra request).
                        # This prevents false stop-outs when the stop was adjusted after a prior low/high.
                        try:
                            if broker_open_keys is not None:
                                ep_key = _canonical_epic(epic)
                                if ep_key:
                                    if direction_up:
                                        if (
                                            str(ep_key).upper(),
                                            direction_up,
                                        ) in broker_open_keys:
                                            already_stopped = False
                                    else:
                                        if any(
                                            k_epic == str(ep_key).upper()
                                            for (k_epic, _) in broker_open_keys
                                        ):
                                            already_stopped = False
                        except Exception:
                            pass
                        if already_stopped:
                            rr = requests.get(
                                f"{CAPITAL_BASE}/api/v1/positions",
                                headers=hdrs,
                                allow_redirects=False,
                                timeout=20,
                            )
                            if rr.ok:
                                payload = None
                                try:
                                    payload = rr.json()
                                except Exception:
                                    payload = None
                                items = []
                                if isinstance(payload, dict):
                                    items = (
                                        payload.get("positions")
                                        or payload.get("list")
                                        or []
                                    )
                                elif isinstance(payload, list):
                                    items = payload
                                for it in items:
                                    mkt = (it or {}).get("market") or {}
                                    pos = (it or {}).get("position") or it or {}
                                    ep2 = (
                                        mkt.get("epic")
                                        or pos.get("epic")
                                        or it.get("epic")
                                    )
                                    dir2 = (
                                        (
                                            pos.get("direction")
                                            or it.get("direction")
                                            or ""
                                        )
                                        .strip()
                                        .upper()
                                    )
                                    if str(ep2 or "").upper() == str(epic).upper():
                                        if not direction_up or dir2 == direction_up:
                                            # Broker still shows this position open → do not drop it locally.
                                            already_stopped = False
                                            break
                    except Exception:
                        pass
                    if already_stopped:
                        if debug:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"{epic}: appears stopped-out already; removing from open list."
                                )
                            )
                        # Enrich stop-out record so frontend can render meta fields
                        try:
                            entry_price_enriched = entry_price
                            entry_vol_enriched = entry_vol
                            # Try to backfill entry refs if missing
                            if entry_price_enriched is None:
                                try:
                                    entry_price_enriched = float(
                                        df["close"].iloc[i_entry]
                                    )
                                except Exception:
                                    entry_price_enriched = None
                            if entry_vol_enriched is None:
                                try:
                                    entry_vol_enriched = float(
                                        df["volume"].iloc[i_entry]
                                    )
                                except Exception:
                                    entry_vol_enriched = None
                            # For stopped-out records, prefer the recorded stop level; only
                            # fall back to broker history if stop is missing.
                            close_info = _recent_close_info(
                                epic, direction=direction or None
                            )
                            try:
                                stp = rec.get("broker_stop")
                                if stp is None:
                                    stp = rec.get("stop")
                            except Exception:
                                stp = None
                            close_price_est = None
                            if isinstance(stp, (int, float)):
                                close_price_est = float(stp)
                            else:
                                close_price_est = close_info.get("close_level")
                            # Quantity best-effort from stored size
                            try:
                                qty_enriched = float(qty)
                            except Exception:
                                qty_enriched = None
                            # PnL estimate (may be imprecise; mid-to-mid, ignores spread/slippage)
                            pnl_est = close_info.get("pnl")
                            pnl_ccy_val = close_info.get("pnl_ccy") or account_ccy
                            try:
                                if (
                                    (pnl_est is None)
                                    and (entry_price_enriched is not None)
                                    and (close_price_est is not None)
                                    and (qty_enriched is not None)
                                ):
                                    per_unit = (
                                        (close_price_est - float(entry_price_enriched))
                                        if side == "long"
                                        else (
                                            float(entry_price_enriched)
                                            - close_price_est
                                        )
                                    )
                                    pnl_est = per_unit * float(qty_enriched)
                                    pnl_ccy_val = account_ccy
                            except Exception:
                                pnl_est = None
                            # Also convert to account currency when possible for consistent UI rendering
                            try:
                                pnl_est_eur = None
                                if isinstance(pnl_est, (int, float)):
                                    if (
                                        pnl_ccy_val
                                        and str(pnl_ccy_val).upper()
                                        != str(account_ccy).upper()
                                    ):
                                        fx = _fx_rate(
                                            str(pnl_ccy_val),
                                            account_ccy,
                                            hdrs,
                                            debug=debug,
                                        )
                                        pnl_est_eur = float(pnl_est) * float(fx)
                                    else:
                                        pnl_est_eur = float(pnl_est)
                            except Exception:
                                pnl_est_eur = None
                            risk_pct_close = rec.get("risk_pct")
                            try:
                                stop_for_risk = (
                                    stp
                                    if isinstance(stp, (int, float))
                                    else close_price_est
                                )
                                rp = _stopped_risk_pct(
                                    entry_price_enriched,
                                    stop_for_risk,
                                    qty_enriched,
                                    rec.get("equity_at_entry"),
                                )
                                if rp is not None:
                                    risk_pct_close = float(rp)
                            except Exception:
                                pass

                            closed_records.append(
                                {
                                    "id": rec.get("id"),
                                    "epic": epic,
                                    "strategy": rec.get("strategy"),
                                    "instrument": rec.get("instrument"),
                                    "direction": direction,
                                    "side": rec.get("side"),
                                    "entry_time_utc": (
                                        rec.get("entry_time_utc")
                                        or rec.get("executed_at_utc")
                                        or rec.get("entry_candle_ts_utc")
                                    ),
                                    "closed_at_utc": datetime.utcnow()
                                    .replace(tzinfo=timezone.utc)
                                    .isoformat(),
                                    "reason": "stopped",
                                    "risk_pct": risk_pct_close,
                                    "risk_pct_initial": rec.get("risk_pct_initial"),
                                    "equity_at_entry": rec.get("equity_at_entry"),
                                    "strategy_stop": rec.get("strategy_stop"),
                                    "broker_stop": rec.get("broker_stop"),
                                    "initial_stop": rec.get("initial_stop"),
                                    "entry_price_est": entry_price_enriched,
                                    "close_price_est": close_price_est,
                                    "qty": qty_enriched,
                                    "pnl_estimate": pnl_est,
                                    "pnl_estimate_eur": pnl_est_eur,
                                    "pnl_ccy": pnl_ccy_val or account_ccy,
                                    "broker_accounts": rec.get("broker_accounts"),
                                    "live_deal_id": rec.get("live_deal_id"),
                                    "demo_deal_id": rec.get("demo_deal_id"),
                                    "notified": False,
                                }
                            )
                        except Exception:
                            # Fall back to minimal record if enrichment fails
                            closed_records.append(
                                {
                                    "id": rec.get("id"),
                                    "epic": epic,
                                    "strategy": rec.get("strategy"),
                                    "direction": direction,
                                    "entry_time_utc": (
                                        rec.get("entry_time_utc")
                                        or rec.get("executed_at_utc")
                                        or rec.get("entry_candle_ts_utc")
                                    ),
                                    "closed_at_utc": datetime.utcnow()
                                    .replace(tzinfo=timezone.utc)
                                    .isoformat(),
                                    "reason": "stopped",
                                    "risk_pct": rec.get("risk_pct"),
                                    "risk_pct_initial": rec.get("risk_pct_initial"),
                                    "equity_at_entry": rec.get("equity_at_entry"),
                                    "strategy_stop": rec.get("strategy_stop"),
                                    "broker_stop": rec.get("broker_stop"),
                                    "initial_stop": rec.get("initial_stop"),
                                    "broker_accounts": rec.get("broker_accounts"),
                                    "live_deal_id": rec.get("live_deal_id"),
                                    "demo_deal_id": rec.get("demo_deal_id"),
                                    "notified": False,
                                }
                            )
                    continue

                try:
                    entry_price_val = (
                        float(entry_price) if entry_price is not None else None
                    )
                except Exception:
                    entry_price_val = None

                strategy_stop_val = None
                strategy_stop_hit = False
                try:
                    strategy_stop_val = rec.get("strategy_stop")
                    if strategy_stop_val is None:
                        strategy_stop_val = rec.get("initial_stop")
                    if strategy_stop_val is None:
                        strategy_stop_val = rec.get("stop")
                except Exception:
                    strategy_stop_val = None

                # Only trail strategy_stop in the full monitor; --stop-only/--trail-only are check-only.
                if not stop_only and not trail_only and not force_close:
                    try:
                        ov_strat = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                        trailing_on_strat = bool(ov_strat.get("trailing_stop_extreme"))
                    except Exception:
                        trailing_on_strat = False
                        ov_strat = {}
                    if (
                        trailing_on_strat
                        and strategy_stop_val is not None
                        and entry_dt is not None
                    ):
                        try:
                            df3 = df[df.index >= entry_dt]
                        except Exception:
                            df3 = None
                        try:
                            base_stop = float(strategy_stop_val)
                        except Exception:
                            base_stop = None
                        if df3 is not None and base_stop is not None and len(df3) >= 1:
                            try:
                                ov_nogslo = dict(ov_strat)
                                ov_nogslo.pop("gslo_min_stop_pct", None)
                            except Exception:
                                ov_nogslo = {}
                            try:
                                suggested = _compute_backtest_like_trailing_stop(
                                    df3,
                                    side=side,
                                    entry_price=entry_price_val,
                                    base_stop=base_stop,
                                    overrides=ov_nogslo,
                                )
                            except Exception:
                                suggested = None
                            if suggested is not None:
                                try:
                                    suggested_f = float(suggested)
                                    base_f = float(base_stop)
                                    eps = 1e-9
                                    if side == "long" or direction == "BUY":
                                        loosens = suggested_f < (base_f - eps)
                                    elif side == "short" or direction == "SELL":
                                        loosens = suggested_f > (base_f + eps)
                                    else:
                                        loosens = True
                                    if loosens:
                                        suggested_f = base_f
                                    suggested = suggested_f
                                except Exception:
                                    pass
                            if (
                                suggested is not None
                                and abs(float(suggested) - float(base_stop)) > 1e-9
                            ):
                                rec["strategy_stop"] = float(suggested)
                                strategy_stop_val = float(suggested)

                # Allow external (streaming) stop checks to force a strategy-stop hit
                forced_hit = False
                if stop_only or trail_only:
                    try:
                        forced_hit = bool(
                            rec.get("strategy_stop_hit")
                            or rec.get("strategy_stop_hit_ts_utc")
                        )
                    except Exception:
                        forced_hit = False
                    if forced_hit and strategy_stop_val is not None:
                        strategy_stop_hit = True
                        if debug:
                            try:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"[DBG] {epic} strategy_stop forced by stream"
                                    )
                                )
                            except Exception:
                                pass

                if not strategy_stop_hit:
                    try:
                        if strategy_stop_val is not None and side in ("long", "short"):
                            sub = df.iloc[max(0, i_entry + 1) :]
                            if side == "long":
                                series = (
                                    sub["low_bid"]
                                    if "low_bid" in sub.columns
                                    else sub["low"]
                                )
                                strategy_stop_hit = bool(
                                    (
                                        series.astype(float) <= float(strategy_stop_val)
                                    ).any()
                                )
                            else:
                                series = (
                                    sub["high_ask"]
                                    if "high_ask" in sub.columns
                                    else sub["high"]
                                )
                                strategy_stop_hit = bool(
                                    (
                                        series.astype(float) >= float(strategy_stop_val)
                                    ).any()
                                )
                    except Exception:
                        strategy_stop_hit = False

                # Compute latest bar refs
                try:
                    last_close = float(df["close"].iloc[-1])
                    last_vol = float(df["volume"].iloc[-1])
                except Exception:
                    last_close = None
                    last_vol = None
                try:
                    ep = entry_price_val if entry_price_val is not None else None
                except Exception:
                    ep = None
                pnl_pos = False
                if ep is not None and last_close is not None:
                    pnl = (last_close - ep) if side == "long" else (ep - last_close)
                    pnl_pos = pnl > 0

                trail_touch_hit = False
                if trail_only:
                    try:
                        trail_touch_hit = bool(
                            rec.get("trail_touch_hit")
                            or rec.get("trail_touch_hit_ts_utc")
                        )
                    except Exception:
                        trail_touch_hit = False
                    if trail_touch_hit and debug:
                        try:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"[DBG] {epic} trail_touch forced by stream"
                                )
                            )
                        except Exception:
                            pass

                reason = None
                if force_close:
                    reason = "force_close"
                elif stop_only:
                    if not strategy_stop_hit:
                        remaining.append(rec)
                        continue
                    reason = "strategy_stop"
                elif trail_only:
                    if strategy_stop_hit:
                        reason = "strategy_stop"
                    elif not trail_touch_hit:
                        remaining.append(rec)
                        continue
                    else:
                        reason = "trail_touch"

                # Determine if an exit is pending before any trailing-stop adjustment
                # so we don't notify/update a stop on the same run that exits.
                if not stop_only and not trail_only and not force_close:
                    days_since = _calc_days_since(
                        df, i_entry, entry_dt, entry_index_found
                    )
                    try:
                        ov_flags = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                        require_pos_flag = bool(
                            ov_flags.get("require_positive_for_exits", True)
                        )
                    except Exception:
                        ov_flags = {}
                        require_pos_flag = True
                    vol_exit_early = False
                    max_hold_exit_early = False
                    if (
                        days_since >= 1
                        and last_vol is not None
                        and (pnl_pos or not require_pos_flag)
                    ):
                        try:
                            ov_tmp = (
                                _strategy_param_overrides(
                                    "Volume Second Entry", epic=epic, symbol=None
                                )
                                or {}
                            )
                        except Exception:
                            ov_tmp = {}
                        mode_tmp = (
                            str(ov_tmp.get("vol_exit_mode", "entry")).strip().lower()
                        )
                        try:
                            vfac_tmp = float(ov_tmp.get("vol_exit_factor", 1.0))
                            if not (vfac_tmp > 0):
                                vfac_tmp = 1.0
                        except Exception:
                            vfac_tmp = 1.0
                        if mode_tmp == "avg20":
                            try:
                                trail = (
                                    df["volume"]
                                    .astype(float)
                                    .rolling(window=20, min_periods=1)
                                    .mean()
                                    .shift(1)
                                )
                                base = (
                                    float(trail.iloc[-1]) if trail is not None else None
                                )
                            except Exception:
                                base = None
                            if base is not None and base > 0:
                                vol_exit_early = float(last_vol) >= base * vfac_tmp
                        elif mode_tmp != "none":
                            if entry_vol is not None:
                                vol_exit_early = (
                                    float(last_vol) >= float(entry_vol) * vfac_tmp
                                )
                    try:
                        ov_mh = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                        mh_tmp = int(ov_mh.get("max_hold_days", 3))
                        if mh_tmp <= 0:
                            mh_tmp = 3
                    except Exception:
                        mh_tmp = 3
                    if days_since >= mh_tmp and (pnl_pos or not require_pos_flag):
                        max_hold_exit_early = True

                # Trailing stop sync:
                #  - strategy stop drives UI/email and strategy-stop exits
                #  - broker_stop (GSLO) is derived from strategy stop + GSLO buffer/min-distance
                if not stop_only and not trail_only and not force_close:
                    try:
                        ov = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                        trailing_on = bool(ov.get("trailing_stop_extreme"))
                    except Exception:
                        trailing_on = False
                        ov = {}
                    if (
                        trailing_on
                        and strategy_stop_val is not None
                        and entry_dt is not None
                        and not (vol_exit_early or max_hold_exit_early)
                    ):
                        try:
                            suggested = float(strategy_stop_val)
                        except Exception:
                            suggested = None
                        if suggested is not None:
                            try:
                                base_display = rec.get("stop")
                                if base_display is None:
                                    base_display = rec.get("strategy_stop")
                                base_display_f = (
                                    float(base_display)
                                    if base_display is not None
                                    else None
                                )
                            except Exception:
                                base_display_f = None

                            reposition = (base_display_f is None) or (
                                abs(float(suggested) - float(base_display_f)) > 1e-9
                            )
                            rec["trailing_stop_recommended"] = float(suggested)
                            rec["trailing_reposition_required"] = bool(reposition)

                            last_notified = rec.get("trailing_last_notified")
                            if (
                                (not dry)
                                and reposition
                                and (
                                    last_notified is None
                                    or abs(float(last_notified) - float(suggested))
                                    > 1e-9
                                )
                            ):
                                try:
                                    self._notify_trailing_reposition(
                                        rec, float(suggested)
                                    )
                                    rec["trailing_last_notified"] = float(suggested)
                                except Exception:
                                    pass

                            # Strategy stop is the displayed/user-facing stop.
                            rec["stop"] = float(suggested)
                            if reposition:
                                rec["trailing_last_updated"] = float(suggested)

                            # Keep broker GSLO separate and further away than strategy stop.
                            try:
                                _refresh_gslo_min_stop(epic, hdrs, debug)
                                ov = (
                                    _strategy_param_overrides(
                                        "Volume Second Entry", epic=epic, symbol=None
                                    )
                                    or ov
                                )
                            except Exception:
                                pass
                            try:
                                gslo_min_pct = ov.get("gslo_min_stop_pct")
                                if gslo_min_pct is not None:
                                    gslo_min_pct = float(gslo_min_pct)
                            except Exception:
                                gslo_min_pct = None
                            dir_for_stop = direction or (
                                "BUY"
                                if side == "long"
                                else "SELL" if side == "short" else None
                            )
                            broker_target = None
                            try:
                                broker_target = _compute_broker_stop_from_strategy(
                                    entry_price_val,
                                    float(suggested),
                                    dir_for_stop,
                                    gslo_min_pct=gslo_min_pct,
                                )
                            except Exception:
                                broker_target = None
                            if broker_target is not None:
                                try:
                                    current_broker = rec.get("broker_stop")
                                    if current_broker is None:
                                        current_broker = stop
                                    current_broker_f = (
                                        float(current_broker)
                                        if current_broker is not None
                                        else None
                                    )
                                except Exception:
                                    current_broker_f = None
                                try:
                                    bt = float(broker_target)
                                except Exception:
                                    bt = None
                                if bt is not None:
                                    # Never loosen broker GSLO updates.
                                    try:
                                        if current_broker_f is not None:
                                            if side == "long" or direction == "BUY":
                                                if bt < (
                                                    float(current_broker_f) - 1e-9
                                                ):
                                                    bt = float(current_broker_f)
                                            elif side == "short" or direction == "SELL":
                                                if bt > (
                                                    float(current_broker_f) + 1e-9
                                                ):
                                                    bt = float(current_broker_f)
                                    except Exception:
                                        pass
                                    broker_reposition = (current_broker_f is None) or (
                                        abs(float(bt) - float(current_broker_f)) > 1e-9
                                    )
                                    if (
                                        broker_reposition
                                        and not dry
                                        and not rec.get("dry_run")
                                    ):
                                        try:
                                            updated = self._update_trailing_stop(
                                                rec, float(bt), hdrs, debug
                                            )
                                            if updated:
                                                rec["broker_stop"] = float(bt)
                                        except Exception:
                                            pass
                                    elif current_broker_f is None:
                                        rec["broker_stop"] = float(bt)

                # 1b) Candle-color reversal exit (optional). This mirrors the backtest
                #     but now respects require_positive_for_exits when enabled:
                #     only exit on an opposite-color bar if PnL is positive (or the
                #     per-instrument override explicitly allows negative exits).
                if not stop_only and not trail_only and not force_close:
                    color_reversal_exit = False
                    try:
                        ov_exit = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                        exit_on_color_reversal = bool(
                            ov_exit.get("exit_on_color_reversal", False)
                        )
                    except Exception:
                        exit_on_color_reversal = False
                    # Use the per-instrument require_positive_for_exits flag; default True.
                    try:
                        require_pos_flag_exit = bool(
                            ov_exit.get("require_positive_for_exits", True)
                        )
                    except Exception:
                        require_pos_flag_exit = True
                    if (
                        exit_on_color_reversal
                        and last_close is not None
                        and (pnl_pos or not require_pos_flag_exit)
                    ):
                        try:
                            last_open = float(df["open"].iloc[-1])
                        except Exception:
                            last_open = None
                        if last_open is not None:
                            if side == "long":
                                if last_close < last_open:
                                    color_reversal_exit = True
                            elif side == "short":
                                if last_close > last_open:
                                    color_reversal_exit = True

                # 2) Volume exit (only if PnL positive) — require a later bar than entry
                #    Behavior respects per-instrument overrides:
                #      • vol_exit_mode: 'entry' (default), 'avg20', or 'none'
                #      • vol_exit_factor: multiplier (default 1.0)
                if not stop_only and not trail_only and not force_close:
                    vol_exit = False
                    days_since = _calc_days_since(
                        df, i_entry, entry_dt, entry_index_found
                    )
                    pending_since_days: Optional[int] = None
                    try:
                        val_pend = rec.get("pending_vol_exit_since_days")
                        if isinstance(val_pend, (int, float)):
                            pending_since_days = int(val_pend)
                    except Exception:
                        pending_since_days = None
                    if (
                        days_since >= 1
                        and last_vol is not None
                        and not color_reversal_exit
                    ):
                        try:
                            ov = (
                                _strategy_param_overrides(
                                    "Volume Second Entry", epic=epic, symbol=None
                                )
                                or {}
                            )
                        except Exception:
                            ov = {}
                        mode = str(ov.get("vol_exit_mode", "entry")).strip().lower()
                        try:
                            vfac = float(ov.get("vol_exit_factor", 1.0))
                            if not (vfac > 0):
                                vfac = 1.0
                        except Exception:
                            vfac = 1.0
                        try:
                            dly = int(ov.get("vol_exit_delay_days", 0))
                            if dly < 0:
                                dly = 0
                        except Exception:
                            dly = 0
                        try:
                            require_pos_flag = bool(
                                ov.get("require_positive_for_exits", True)
                            )
                        except Exception:
                            require_pos_flag = True
                        try:
                            require_exit_same_color = bool(
                                ov.get("require_exit_same_color", False)
                            )
                        except Exception:
                            require_exit_same_color = False

                        cond_vol = False
                        if mode == "none":
                            cond_vol = False
                        elif mode == "avg20":
                            # trailing average over previous 20 bars (exclude current bar)
                            try:
                                trail = (
                                    df["volume"]
                                    .astype(float)
                                    .rolling(window=20, min_periods=1)
                                    .mean()
                                    .shift(1)
                                )
                                base = (
                                    float(trail.iloc[-1]) if trail is not None else None
                                )
                            except Exception:
                                base = None
                            if base is not None and base > 0:
                                cond_vol = float(last_vol) >= base * vfac
                        else:
                            # default: compare against entry bar's volume
                            if entry_vol is not None:
                                cond_vol = float(last_vol) >= float(entry_vol) * vfac

                        # Auto-heal can drop the delayed-exit pending marker (or corrupt the
                        # stored entry_volume). If we are using a delayed volume exit and the
                        # pending marker is missing, reconstruct it from historical candles so
                        # the exit can mature as intended.
                        if (
                            dly
                            and dly > 0
                            and pending_since_days is None
                            and mode != "none"
                        ):
                            try:
                                needs_reconstruct = bool(
                                    rec.get("recovered_broker_only")
                                ) or (str(rec.get("source") or "") == "auto.heal")
                            except Exception:
                                needs_reconstruct = False
                            if needs_reconstruct:
                                try:
                                    pending_sim: Optional[int] = None
                                    trail_sim = None
                                    if mode == "avg20":
                                        try:
                                            trail_sim = (
                                                df["volume"]
                                                .astype(float)
                                                .rolling(window=20, min_periods=1)
                                                .mean()
                                                .shift(1)
                                            )
                                        except Exception:
                                            trail_sim = None
                                    start = int(i_entry) + 1
                                    for j in range(start, len(df)):
                                        ds_j = int(j - int(i_entry))
                                        pnl_ok_j = True
                                        if require_pos_flag:
                                            pnl_ok_j = False
                                            if entry_price_val is not None:
                                                try:
                                                    c_j = float(df["close"].iloc[j])
                                                    epv = float(entry_price_val)
                                                    pnl_j = (
                                                        (c_j - epv)
                                                        if side == "long"
                                                        else (epv - c_j)
                                                    )
                                                    pnl_ok_j = pnl_j > 0
                                                except Exception:
                                                    pnl_ok_j = False

                                        # If pending has matured on this day, we should have exited.
                                        # Once the delay window is satisfied, do not re-gate on color.
                                        if (
                                            (pending_sim is not None)
                                            and (ds_j >= int(pending_sim) + max(1, dly))
                                            and pnl_ok_j
                                        ):
                                            exit_ok = True
                                            if exit_ok:
                                                pending_since_days = int(pending_sim)
                                                break

                                        # Otherwise, see if the trigger condition fired on this day
                                        try:
                                            v_j = float(df["volume"].iloc[j])
                                        except Exception:
                                            v_j = None
                                        cond_j = False
                                        if v_j is not None:
                                            if mode == "avg20":
                                                base_j = None
                                                try:
                                                    if trail_sim is not None:
                                                        base_j = float(
                                                            trail_sim.iloc[j]
                                                        )
                                                except Exception:
                                                    base_j = None
                                                if base_j is not None and base_j > 0:
                                                    cond_j = (
                                                        float(v_j)
                                                        >= float(base_j) * vfac
                                                    )
                                            else:
                                                if entry_vol is not None:
                                                    cond_j = (
                                                        float(v_j)
                                                        >= float(entry_vol) * vfac
                                                    )
                                        if cond_j and pnl_ok_j:
                                            pending_sim = int(ds_j)

                                    if (
                                        pending_since_days is None
                                        and pending_sim is not None
                                    ):
                                        pending_since_days = int(pending_sim)
                                    if pending_since_days is not None:
                                        rec["pending_vol_exit_since_days"] = int(
                                            pending_since_days
                                        )
                                except Exception:
                                    pass

                        vol_exit_matured = False
                        if dly and dly > 0:
                            if (
                                (pending_since_days is not None)
                                and (
                                    days_since >= int(pending_since_days) + max(1, dly)
                                )
                                and (pnl_pos or not require_pos_flag)
                            ):
                                vol_exit = True
                                vol_exit_matured = True
                            elif cond_vol and (pnl_pos or not require_pos_flag):
                                pending_since_days = int(days_since)
                        else:
                            if cond_vol and (pnl_pos or not require_pos_flag):
                                vol_exit = True

                        # Optional same-color gate for the volume-exit candle
                        # Skip the gate when a delayed exit has already matured; we should
                        # not re-evaluate colour on a partial live bar once the delay window
                        # has been satisfied.
                        if (
                            vol_exit
                            and require_exit_same_color
                            and not vol_exit_matured
                        ):
                            try:
                                o_last = float(df["open"].iloc[-1])
                                c_last = float(df["close"].iloc[-1])
                                color_ok = (
                                    (c_last > o_last)
                                    if side == "long"
                                    else (c_last < o_last)
                                )
                            except Exception:
                                color_ok = False
                            if not color_ok:
                                vol_exit = False

                        # Persist pending marker when using delayed exits
                        if dly and dly > 0:
                            if vol_exit or pending_since_days is None:
                                try:
                                    rec.pop("pending_vol_exit_since_days", None)
                                except Exception:
                                    pass
                            else:
                                rec["pending_vol_exit_since_days"] = int(
                                    pending_since_days
                                )

                # 3) Max-hold positive-only: use per-instrument override; keep checking daily otherwise
                if not stop_only and not trail_only and not force_close:
                    max_hold_exit = False
                    try:
                        ov = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                        mh = int(ov.get("max_hold_days", 3))
                        if mh <= 0:
                            mh = 3
                        require_pos_flag = bool(
                            ov.get("require_positive_for_exits", True)
                        )
                    except Exception:
                        mh = 3
                        require_pos_flag = True
                    if (
                        days_since >= mh
                        and (pnl_pos or not require_pos_flag)
                        and not color_reversal_exit
                    ):
                        max_hold_exit = True

                    if debug:
                        try:
                            entry_dt_label = (
                                entry_dt.isoformat() if entry_dt is not None else None
                            )
                        except Exception:
                            entry_dt_label = None
                        try:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"[DBG] {epic} entry_dt={entry_dt_label} i_entry={i_entry} "
                                    f"days_since={days_since} last_close={_fmt_px(last_close)} "
                                    f"entry={_fmt_px(entry_price)} pnl_pos={pnl_pos} "
                                    f"vol_exit={vol_exit} max_hold_exit={max_hold_exit}"
                                )
                            )
                        except Exception:
                            pass

                    if color_reversal_exit:
                        reason = "color_reversal"
                    else:
                        reason = (
                            "volume_exit"
                            if vol_exit
                            else ("max_hold_positive" if max_hold_exit else None)
                        )
                    if (reason is None) and pending_close_retry:
                        pending_reason_raw = rec.get("pending_close_reason")
                        if pending_reason_raw:
                            reason = str(pending_reason_raw)
                    if debug:
                        try:
                            self.stdout.write(
                                self.style.WARNING(f"[DBG] {epic} exit_reason={reason}")
                            )
                        except Exception:
                            pass
                    if not reason:
                        remaining.append(rec)
                        continue

                pending_reason_value = str(
                    rec.get("pending_close_reason") or reason or ""
                )
                # Any pending monitor-driven close should retry both accounts in parallel.
                if pending_close_retry and pending_reason_value:
                    pending_reason = pending_reason_value
                    try:
                        if direction == "BUY":
                            close_dir_pending = "SELL"
                        elif direction == "SELL":
                            close_dir_pending = "BUY"
                        elif side == "long":
                            close_dir_pending = "SELL"
                        else:
                            close_dir_pending = "BUY"
                    except Exception:
                        close_dir_pending = "SELL"

                    if dry or rec.get("dry_run"):
                        remaining.append(rec)
                        continue

                    parallel_results = self._close_demo_and_live_parallel(
                        rec=rec,
                        close_direction=close_dir_pending,
                        headers=hdrs,
                        debug=debug,
                    )
                    demo_result = parallel_results.get("demo") or self._close_result(
                        account="demo",
                        ok=False,
                        status="missing_result",
                        message="demo_missing_parallel_result",
                    )
                    live_result = parallel_results.get("live") or self._close_result(
                        account="live",
                        ok=False,
                        status="missing_result",
                        message="live_missing_parallel_result",
                    )

                    if bool(live_result.get("ok")) and bool(
                        live_result.get("required")
                    ):
                        _refresh_live_open_snapshot()

                    if bool(demo_result.get("ok")) and bool(live_result.get("ok")):
                        closed_records.append(
                            self._build_parallel_close_final_record(
                                rec=rec,
                                reason=pending_reason,
                                demo_result=demo_result,
                                live_result=live_result,
                                entry_price=entry_price,
                                qty=float(qty),
                                side=side,
                                last_close=last_close,
                                strategy_stop_val=(
                                    float(strategy_stop_val)
                                    if isinstance(strategy_stop_val, (int, float))
                                    else None
                                ),
                                stop=(
                                    float(stop)
                                    if isinstance(stop, (int, float))
                                    else None
                                ),
                                account_ccy=account_ccy,
                                headers=hdrs,
                                debug=debug,
                                meta_ccy_cache=_meta_ccy_cache,
                            )
                        )
                        try:
                            ep_key = _canonical_epic(epic)
                            dir_key = str(direction or "").strip().upper()
                            if ep_key and dir_key:
                                close_attempt_keys.add((str(ep_key).upper(), dir_key))
                        except Exception:
                            pass
                    else:
                        if (not bool(demo_result.get("ok"))) or (
                            (not bool(live_result.get("ok")))
                            and bool(live_result.get("required"))
                        ):
                            self._notify_parallel_close_failure_once(
                                rec=rec,
                                epic=str(epic),
                                order={},
                                reason=pending_reason,
                                demo_result=demo_result,
                                live_result=live_result,
                            )
                        remaining.append(
                            self._build_pending_parallel_close_record(
                                rec=rec,
                                reason=pending_reason,
                                demo_result=demo_result,
                                live_result=live_result,
                            )
                        )
                    continue

                # Live-only retry path: demo already closed in a prior run, finalize only after LIVE is closed too.
                if pending_live_retry:
                    pending_reason = str(
                        rec.get("pending_close_reason") or reason or "strategy_stop"
                    )
                    try:
                        if direction == "BUY":
                            close_dir_pending = "SELL"
                        elif direction == "SELL":
                            close_dir_pending = "BUY"
                        elif side == "long":
                            close_dir_pending = "SELL"
                        else:
                            close_dir_pending = "BUY"
                    except Exception:
                        close_dir_pending = "SELL"

                    try:
                        live_meta_pending = self._get_live_account_meta(rec)
                    except Exception:
                        live_meta_pending = None
                    if not isinstance(live_meta_pending, dict):
                        rec2 = dict(rec)
                        rec2["close_pending"] = True
                        rec2["live_close_pending"] = True
                        rec2["pending_close_reason"] = pending_reason
                        rec2["last_close_stage"] = "live"
                        rec2["last_close_error"] = "missing_live_deal_id"
                        rec2["last_live_close_error"] = "missing_live_deal_id"
                        rec2["last_close_attempt_utc"] = (
                            datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()
                        )
                        remaining.append(rec2)
                        continue

                    live_open_state = _live_position_open_for_record(
                        rec, direction_hint=direction
                    )
                    if live_open_state is None:
                        # Unknown live state (API unavailable): keep pending and retry later.
                        rec2 = dict(rec)
                        rec2["close_pending"] = True
                        rec2["live_close_pending"] = True
                        rec2["pending_close_reason"] = pending_reason
                        rec2["last_close_stage"] = "live"
                        rec2["last_close_error"] = "live_state_unknown"
                        rec2["last_live_close_error"] = "live_state_unknown"
                        rec2["last_close_attempt_utc"] = (
                            datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()
                        )
                        remaining.append(rec2)
                        continue

                    if live_open_state:
                        if dry or rec.get("dry_run"):
                            continue
                        live_res_pending = self._close_live_mirror_position(
                            rec=rec,
                            close_direction=close_dir_pending,
                            debug=debug,
                        )
                        if not bool(live_res_pending.get("ok")):
                            try:
                                self._notify_live_mirror_close_failure(
                                    epic=str(epic),
                                    order={},
                                    reason=str(
                                        live_res_pending.get("message")
                                        or "live_close_failed"
                                    ),
                                    rec=rec,
                                )
                            except Exception:
                                pass
                            rec2 = dict(rec)
                            rec2["close_pending"] = True
                            rec2["live_close_pending"] = True
                            rec2["pending_close_reason"] = pending_reason
                            rec2["last_close_stage"] = "live"
                            rec2["last_close_error"] = str(
                                live_res_pending.get("message") or "live_close_failed"
                            )
                            rec2["last_live_close_error"] = str(
                                live_res_pending.get("message") or "live_close_failed"
                            )
                            rec2["last_close_attempt_utc"] = (
                                datetime.utcnow()
                                .replace(tzinfo=timezone.utc)
                                .isoformat()
                            )
                            remaining.append(rec2)
                            continue
                        if isinstance(live_res_pending.get("fill_price"), (int, float)):
                            rec["live_close_fill_price"] = float(
                                live_res_pending.get("fill_price")
                            )
                        if isinstance(live_res_pending.get("ack"), dict):
                            rec["live_close_ack"] = live_res_pending.get("ack")
                        rec["live_close_status"] = live_res_pending.get("status")
                        rec["live_close_reason"] = live_res_pending.get("message")
                        rec["live_closed_at_utc"] = (
                            live_res_pending.get("closed_at_utc")
                            or datetime.utcnow()
                            .replace(tzinfo=timezone.utc)
                            .isoformat()
                        )
                        _refresh_live_open_snapshot()

                    # At this point, demo is closed and live is not open anymore -> finalize local close.
                    try:
                        qty_pending = float(qty)
                    except Exception:
                        qty_pending = 1.0
                    close_price_pending = None
                    try:
                        if isinstance(rec.get("demo_close_fill_price"), (int, float)):
                            close_price_pending = float(
                                rec.get("demo_close_fill_price")
                            )
                        elif rec.get("strategy_stop") is not None:
                            close_price_pending = float(rec.get("strategy_stop"))
                        elif rec.get("stop") is not None:
                            close_price_pending = float(rec.get("stop"))
                    except Exception:
                        close_price_pending = None
                    pnl_pending = None
                    pnl_pending_eur = None
                    try:
                        ep_val = float(entry_price) if entry_price is not None else None
                        if ep_val is not None and close_price_pending is not None:
                            per_unit = (
                                (float(close_price_pending) - ep_val)
                                if side == "long"
                                else (ep_val - float(close_price_pending))
                            )
                            pnl_pending = per_unit * float(qty_pending)
                            pnl_pending_eur = float(pnl_pending)
                    except Exception:
                        pnl_pending = None
                        pnl_pending_eur = None
                    closed_records.append(
                        {
                            "id": rec.get("id"),
                            "epic": epic,
                            "strategy": rec.get("strategy"),
                            "instrument": rec.get("instrument"),
                            "direction": direction,
                            "side": rec.get("side"),
                            "entry_time_utc": (
                                rec.get("entry_time_utc")
                                or rec.get("executed_at_utc")
                                or rec.get("entry_candle_ts_utc")
                            ),
                            "closed_at_utc": datetime.utcnow()
                            .replace(tzinfo=timezone.utc)
                            .isoformat(),
                            "reason": pending_reason,
                            "risk_pct": rec.get("risk_pct"),
                            "risk_pct_initial": rec.get("risk_pct_initial"),
                            "equity_at_entry": rec.get("equity_at_entry"),
                            "strategy_stop": rec.get("strategy_stop"),
                            "broker_stop": rec.get("broker_stop"),
                            "initial_stop": rec.get("initial_stop"),
                            "entry_price_est": entry_price,
                            "close_price_est": close_price_pending,
                            "qty": float(qty_pending),
                            "pnl_estimate": pnl_pending,
                            "pnl_estimate_eur": pnl_pending_eur,
                            "pnl_ccy": account_ccy,
                            "broker_accounts": rec.get("broker_accounts"),
                            "live_deal_id": rec.get("live_deal_id"),
                            "demo_deal_id": rec.get("demo_deal_id"),
                            "notified": False,
                        }
                    )
                    try:
                        ep_key = _canonical_epic(epic)
                        dir_key = str(direction or "").strip().upper()
                        if ep_key and dir_key:
                            close_attempt_keys.add((str(ep_key).upper(), dir_key))
                    except Exception:
                        pass
                    continue

                # Submit closing order (opposite direction) via positions/otc MARKET
                if direction == "BUY":
                    close_dir = "SELL"
                elif direction == "SELL":
                    close_dir = "BUY"
                elif side == "long":
                    close_dir = "SELL"
                else:
                    close_dir = "BUY"
                try:
                    ep_key = _canonical_epic(epic)
                    dir_key = str(direction or close_dir).strip().upper()
                    if ep_key and dir_key:
                        close_attempt_keys.add((str(ep_key).upper(), dir_key))
                except Exception:
                    pass
                order = {
                    "epic": epic,
                    "direction": close_dir,
                    "size": round(qty, 6),
                    "orderType": "MARKET",
                    "forceOpen": False,
                    "guaranteedStop": False,
                    "expiry": "-",
                }
                self.stdout.write(
                    self.style.WARNING(
                        f"Closing {epic} → reason={reason} order={order}"
                    )
                )
                if dry or rec.get("dry_run"):
                    # Do not alter open list on dry-run; just report
                    continue

                # All monitor-driven exits close demo/live in parallel to minimize account drift.
                if reason:
                    parallel_results = self._close_demo_and_live_parallel(
                        rec=rec,
                        close_direction=close_dir,
                        headers=hdrs,
                        debug=debug,
                    )
                    demo_result = parallel_results.get("demo") or self._close_result(
                        account="demo",
                        ok=False,
                        status="missing_result",
                        message="demo_missing_parallel_result",
                    )
                    live_result = parallel_results.get("live") or self._close_result(
                        account="live",
                        ok=False,
                        status="missing_result",
                        message="live_missing_parallel_result",
                    )

                    if bool(live_result.get("ok")) and bool(
                        live_result.get("required")
                    ):
                        _refresh_live_open_snapshot()

                    if bool(demo_result.get("ok")) and bool(live_result.get("ok")):
                        closed_records.append(
                            self._build_parallel_close_final_record(
                                rec=rec,
                                reason=reason,
                                demo_result=demo_result,
                                live_result=live_result,
                                entry_price=entry_price,
                                qty=float(qty),
                                side=side,
                                last_close=last_close,
                                strategy_stop_val=(
                                    float(strategy_stop_val)
                                    if isinstance(strategy_stop_val, (int, float))
                                    else None
                                ),
                                stop=(
                                    float(stop)
                                    if isinstance(stop, (int, float))
                                    else None
                                ),
                                account_ccy=account_ccy,
                                headers=hdrs,
                                debug=debug,
                                meta_ccy_cache=_meta_ccy_cache,
                            )
                        )
                    else:
                        if (not bool(demo_result.get("ok"))) or (
                            (not bool(live_result.get("ok")))
                            and bool(live_result.get("required"))
                        ):
                            self._notify_parallel_close_failure_once(
                                rec=rec,
                                epic=str(epic),
                                order=order,
                                reason=reason,
                                demo_result=demo_result,
                                live_result=live_result,
                            )
                        remaining.append(
                            self._build_pending_parallel_close_record(
                                rec=rec,
                                reason=reason,
                                demo_result=demo_result,
                                live_result=live_result,
                            )
                        )
                    continue

                # Determine broker size before closing to avoid size mismatch
                try:
                    qty_broker = None
                    rpos = requests.get(
                        f"{CAPITAL_BASE}/api/v1/positions",
                        headers=hdrs,
                        allow_redirects=False,
                        timeout=20,
                    )
                    if rpos.ok:
                        payload = rpos.json() or {}
                        items = (
                            payload.get("positions") or payload.get("list") or payload
                            if isinstance(payload, list)
                            else []
                        )
                        for it in items:
                            mkt = (it or {}).get("market") or {}
                            p2 = (it or {}).get("position") or it or {}
                            ep2 = mkt.get("epic") or p2.get("epic") or it.get("epic")
                            dir2 = (
                                (p2.get("direction") or it.get("direction") or "")
                                .strip()
                                .upper()
                            )
                            if str(ep2 or "").upper() == str(epic).upper() and (
                                not direction or dir2 == str(direction).upper()
                            ):
                                q2 = (
                                    p2.get("size")
                                    or p2.get("dealSize")
                                    or p2.get("quantity")
                                )
                                try:
                                    qty_broker = float(q2)
                                except Exception:
                                    qty_broker = None
                                break
                    if isinstance(qty_broker, (int, float)) and qty_broker > 0:
                        order["size"] = round(float(qty_broker), 6)
                except Exception:
                    pass

                # Ensure account header present and prefer dealId-targeted close
                try:
                    if "X-CAP-ACCOUNT-ID" not in hdrs:
                        acct = requests.get(
                            f"{CAPITAL_BASE}/api/v1/accounts",
                            headers=hdrs,
                            allow_redirects=False,
                            timeout=20,
                        )
                        if acct.ok:
                            data = acct.json() or {}
                            accs = (
                                data.get("accounts") if isinstance(data, dict) else None
                            )
                            if isinstance(accs, list) and accs:
                                aid = (accs[0] or {}).get("accountId")
                                if isinstance(aid, str) and aid:
                                    hdrs["X-CAP-ACCOUNT-ID"] = aid
                except Exception:
                    pass
                deal_id = None
                try:
                    rid = (rec or {}).get("id")
                    if isinstance(rid, str) and rid and not rid.startswith("local-"):
                        deal_id = rid
                        order.setdefault("dealId", rid)
                except Exception:
                    deal_id = None

                try:
                    use_delete = bool(deal_id)
                    url = (
                        broker_url(CAPITAL_BASE, "positions", deal_id)
                        if use_delete
                        else f"{CAPITAL_BASE}/api/v1/positions"
                    )
                    if debug:
                        try:
                            if use_delete:
                                self.stdout.write(self.style.WARNING(f"DELETE {url}"))
                            else:
                                self.stdout.write(
                                    self.style.WARNING(f"POST {url} → {order}")
                                )
                        except Exception:
                            pass
                    if use_delete:
                        resp = requests.delete(
                            url, headers=hdrs, allow_redirects=False, timeout=30
                        )
                    else:
                        resp = requests.post(
                            url,
                            headers=hdrs,
                            json=order,
                            allow_redirects=False,
                            timeout=30,
                        )
                    if not resp.ok:
                        # If force-close via DELETE fails, fall back to normal close order
                        if use_delete:
                            try:
                                fb_url = f"{CAPITAL_BASE}/api/v1/positions"
                                if debug:
                                    self.stdout.write(
                                        self.style.WARNING(
                                            f"DELETE failed; fallback POST {fb_url} → {order}"
                                        )
                                    )
                                resp = requests.post(
                                    fb_url,
                                    headers=hdrs,
                                    json=order,
                                    allow_redirects=False,
                                    timeout=30,
                                )
                            except Exception:
                                resp = None
                        if (resp is None) or (not getattr(resp, "ok", False)):
                            status = (
                                getattr(resp, "status_code", "n/a")
                                if resp is not None
                                else "n/a"
                            )
                            text = getattr(resp, "text", "") if resp is not None else ""
                            self.stderr.write(
                                f"Close order failed: HTTP {status} {text}"
                            )
                            remaining.append(rec)
                            continue
                    ack = (
                        resp.json()
                        if resp.headers.get("Content-Type", "").startswith(
                            "application/json"
                        )
                        else {}
                    )
                except Exception as e:
                    self.stderr.write(f"Close order failed: {e}")
                    remaining.append(rec)
                    continue

                # Try to resolve actual fill price and status via confirms API
                fill_price = None
                confirm_status_ok = None
                try:
                    deal_ref = (ack or {}).get("dealReference")
                    if deal_ref:
                        conf_url = broker_url(CAPITAL_BASE, "confirms", deal_ref)
                        for attempt in range(1, 6):
                            r = requests.get(
                                conf_url,
                                headers=hdrs,
                                allow_redirects=False,
                                timeout=20,
                            )
                            if r.ok:
                                try:
                                    cj = r.json() or {}
                                except Exception:
                                    cj = {}
                                try:
                                    ad0 = (cj.get("affectedDeals") or [])[0] or {}
                                except Exception:
                                    ad0 = {}
                                for k in ("level", "price", "closeLevel", "closePrice"):
                                    try:
                                        v = ad0.get(k)
                                        if v is not None:
                                            fill_price = float(v)
                                            break
                                    except Exception:
                                        pass
                                if fill_price is None:
                                    for k in (
                                        "level",
                                        "price",
                                        "closeLevel",
                                        "closePrice",
                                    ):
                                        try:
                                            v = cj.get(k)
                                            if v is not None:
                                                fill_price = float(v)
                                                break
                                        except Exception:
                                            pass
                                try:
                                    st = (
                                        (cj.get("dealStatus") or cj.get("status") or "")
                                        .strip()
                                        .upper()
                                    )
                                except Exception:
                                    st = ""
                                if st in {"ACCEPTED", "SUCCESS", "FILLED", "EXECUTED"}:
                                    confirm_status_ok = True
                                elif st in {"REJECTED", "FAILED", "ERROR"}:
                                    confirm_status_ok = False
                                if (
                                    confirm_status_ok is not None
                                    and fill_price is not None
                                ):
                                    break
                            try:
                                import time as _t

                                _t.sleep(0.25 * attempt)
                            except Exception:
                                pass
                except Exception:
                    fill_price = None

                # Re-check broker open positions after submit
                still_open_after = True
                try:
                    rr2 = requests.get(
                        f"{CAPITAL_BASE}/api/v1/positions",
                        headers=hdrs,
                        allow_redirects=False,
                        timeout=20,
                    )
                    if rr2.ok:
                        payload2 = rr2.json() or {}
                        items2 = (
                            payload2.get("positions")
                            or payload2.get("list")
                            or payload2
                            if isinstance(payload2, list)
                            else []
                        )
                        present = False
                        for it2 in items2:
                            mkt2 = (it2 or {}).get("market") or {}
                            pos2 = (it2 or {}).get("position") or it2 or {}
                            ep2 = (
                                mkt2.get("epic") or pos2.get("epic") or it2.get("epic")
                            )
                            dir2 = (
                                (pos2.get("direction") or it2.get("direction") or "")
                                .strip()
                                .upper()
                            )
                            if str(ep2 or "").upper() == str(epic).upper():
                                if not direction or dir2 == str(direction).upper():
                                    present = True
                                    break
                        still_open_after = present
                except Exception:
                    still_open_after = True

                # Double-check: brief pause then re-poll, including dealId match when available
                if still_open_after:
                    try:
                        import time as _t

                        _t.sleep(0.4)
                        rr3 = requests.get(
                            f"{CAPITAL_BASE}/api/v1/positions",
                            headers=hdrs,
                            allow_redirects=False,
                            timeout=20,
                        )
                        if rr3.ok:
                            payload3 = rr3.json() or {}
                            items3 = (
                                payload3.get("positions")
                                or payload3.get("list")
                                or payload3
                                if isinstance(payload3, list)
                                else []
                            )
                            present3 = False
                            for it3 in items3:
                                mkt3 = (it3 or {}).get("market") or {}
                                pos3 = (it3 or {}).get("position") or it3 or {}
                                ep3 = (
                                    mkt3.get("epic")
                                    or pos3.get("epic")
                                    or it3.get("epic")
                                )
                                dir3 = (
                                    (
                                        pos3.get("direction")
                                        or it3.get("direction")
                                        or ""
                                    )
                                    .strip()
                                    .upper()
                                )
                                if str(ep3 or "").upper() == str(epic).upper():
                                    if not direction or dir3 == str(direction).upper():
                                        present3 = True
                                        # If original record had a real dealId, try to confirm presence by id
                                        rid3 = (rec or {}).get("id")
                                        if (
                                            isinstance(rid3, str)
                                            and rid3
                                            and not rid3.startswith("local-")
                                        ):
                                            did3 = pos3.get("dealId") or it3.get(
                                                "dealId"
                                            )
                                            if did3 and str(did3) != rid3:
                                                # different aggregated id; keep present3 as True
                                                pass
                                        break
                            still_open_after = present3
                    except Exception:
                        pass

                if confirm_status_ok is False or still_open_after:
                    # Consider failure/ambiguous; keep locally and notify owner
                    try:
                        rec2 = dict(rec)
                        rec2["close_pending"] = True
                        rec2["pending_close_reason"] = reason
                        rec2["live_close_pending"] = bool(rec.get("live_close_pending"))
                        rec2["last_close_stage"] = "demo"
                        rec2["last_close_attempt_utc"] = (
                            datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()
                        )
                        rec2["last_close_error"] = (
                            "confirm_rejected"
                            if confirm_status_ok is False
                            else "broker_still_open"
                        )
                    except Exception:
                        rec2 = rec
                    try:
                        txt = f"Close attempt failed/ambiguous for {epic}. Order: {order}. ConfirmOK={confirm_status_ok}. StillOpen={still_open_after}."
                        self._notify_close_failure_once(
                            rec=rec2 if isinstance(rec2, dict) else rec,
                            epic=str(epic),
                            subject="Close failure alert",
                            text=txt,
                            reason=(
                                "confirm_rejected"
                                if confirm_status_ok is False
                                else "broker_still_open"
                            ),
                            scope="demo",
                        )
                    except Exception:
                        pass
                    remaining.append(rec2)
                    continue

                # Mirror close on LIVE for dual-account trades opened from 2026-03-01 UTC onward.
                live_close_required = False
                live_result = self._close_result(
                    account="live",
                    ok=True,
                    status="not_required",
                    message="live_not_required",
                    required=False,
                )
                try:
                    live_meta = self._get_live_account_meta(rec)
                except Exception:
                    live_meta = None
                if isinstance(live_meta, dict):
                    live_close_required = True
                    # If LIVE no longer shows this position as open, treat as already closed.
                    live_open_state = _live_position_open_for_record(
                        rec, direction_hint=direction
                    )
                    if live_open_state is False:
                        live_result = self._close_result(
                            account="live",
                            ok=True,
                            status="already_closed",
                            message="live_already_closed",
                            closed_at_utc=datetime.utcnow()
                            .replace(tzinfo=timezone.utc)
                            .isoformat(),
                        )
                    else:
                        live_result = self._close_live_mirror_position(
                            rec=rec,
                            close_direction=close_dir,
                            debug=debug,
                        )
                        if bool(live_result.get("ok")):
                            _refresh_live_open_snapshot()
                    if not bool(live_result.get("ok")):
                        try:
                            self._notify_live_mirror_close_failure(
                                epic=str(epic),
                                order=order,
                                reason=str(
                                    live_result.get("message") or "live_close_failed"
                                ),
                                rec=rec,
                            )
                        except Exception:
                            pass
                if live_close_required and (not bool(live_result.get("ok"))):
                    try:
                        rec2 = dict(rec)
                        now_iso = (
                            datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()
                        )
                        rec2["close_pending"] = True
                        rec2["live_close_pending"] = True
                        rec2["pending_close_reason"] = reason
                        rec2["last_close_stage"] = "live"
                        rec2["last_close_attempt_utc"] = now_iso
                        rec2["last_close_error"] = str(
                            live_result.get("message") or "live_close_failed"
                        )
                        rec2["last_live_close_error"] = str(
                            live_result.get("message") or "live_close_failed"
                        )
                        # Demo close already succeeded in this path; keep that state for live-only retries.
                        rec2["demo_closed_at_utc"] = now_iso
                        if isinstance(fill_price, (int, float)):
                            rec2["demo_close_fill_price"] = float(fill_price)
                        if isinstance(ack, dict):
                            rec2["demo_close_ack"] = ack
                        rec2["live_close_status"] = live_result.get("status")
                        rec2["live_close_reason"] = live_result.get("message")
                        remaining.append(rec2)
                    except Exception:
                        remaining.append(rec)
                    continue

                # Record closed trade
                pnl_est = None
                pnl_est_eur = None
                try:
                    px_close = (
                        float(fill_price)
                        if fill_price is not None
                        else (float(last_close) if last_close is not None else None)
                    )
                    if ep is not None and px_close is not None:
                        per_unit = (
                            (px_close - ep) if side == "long" else (ep - px_close)
                        )
                        pnl_est = per_unit * float(qty)
                        # Convert to account currency using instrument ccy + multiplier
                        try:
                            ep_up = str(epic or "").upper()
                            inst_ccy, mult = _meta_ccy_cache.get(ep_up, (None, 1.0))
                            if inst_ccy is None:
                                mkt_meta = (
                                    _get_market_meta(ep_up, hdrs, debug=debug) or {}
                                )
                                inst_ccy, mult = _extract_inst_ccy_and_multiplier(
                                    mkt_meta
                                )
                                _meta_ccy_cache[ep_up] = (inst_ccy, mult)
                            fx = (
                                _fx_rate(inst_ccy, account_ccy, hdrs, debug=debug)
                                if inst_ccy
                                else 1.0
                            )
                            if isinstance(pnl_est, (int, float)):
                                pnl_est_eur = (
                                    float(pnl_est)
                                    * float(
                                        mult
                                        if (isinstance(mult, (int, float)) and mult > 0)
                                        else 1.0
                                    )
                                    * float(fx)
                                )
                        except Exception:
                            pnl_est_eur = None
                except Exception:
                    pnl_est = None
                    pnl_est_eur = None

                # If broker-side reason is ambiguous but PnL is negative, treat as stopped
                try:
                    if reason == "broker_closed":
                        val = (
                            pnl_est_eur
                            if isinstance(pnl_est_eur, (int, float))
                            else (
                                pnl_est if isinstance(pnl_est, (int, float)) else None
                            )
                        )
                        if isinstance(val, (int, float)) and (val < 0):
                            reason = "stopped"
                except Exception:
                    pass
                risk_pct_close = rec.get("risk_pct")
                try:
                    if reason in ("stopped", "strategy_stop"):
                        stop_for_risk = (
                            stop
                            if stop is not None
                            else (
                                float(fill_price)
                                if fill_price is not None
                                else last_close
                            )
                        )
                        if reason == "strategy_stop" and strategy_stop_val is not None:
                            stop_for_risk = float(strategy_stop_val)
                        rp = _stopped_risk_pct(
                            entry_price, stop_for_risk, qty, rec.get("equity_at_entry")
                        )
                        if rp is not None:
                            risk_pct_close = float(rp)
                except Exception:
                    pass

                close_price_est = (
                    float(fill_price) if fill_price is not None else last_close
                )
                if reason in ("stopped", "strategy_stop"):
                    try:
                        stop_ref = None
                        if reason == "strategy_stop" and strategy_stop_val is not None:
                            stop_ref = float(strategy_stop_val)
                        elif stop is not None:
                            stop_ref = float(stop)
                        if stop_ref is None:
                            raise ValueError("missing stop_ref")
                        close_price_est = float(stop_ref)
                        if entry_price is not None and close_price_est is not None:
                            per_unit = (
                                (float(close_price_est) - float(entry_price))
                                if side == "long"
                                else (float(entry_price) - float(close_price_est))
                            )
                            pnl_est = per_unit * float(qty)
                            try:
                                ep_up = str(epic or "").upper()
                                inst_ccy, mult = _meta_ccy_cache.get(ep_up, (None, 1.0))
                                if inst_ccy is None:
                                    mkt_meta = (
                                        _get_market_meta(ep_up, hdrs, debug=debug) or {}
                                    )
                                    inst_ccy, mult = _extract_inst_ccy_and_multiplier(
                                        mkt_meta
                                    )
                                    _meta_ccy_cache[ep_up] = (inst_ccy, mult)
                                fx = (
                                    _fx_rate(inst_ccy, account_ccy, hdrs, debug=debug)
                                    if inst_ccy
                                    else 1.0
                                )
                                if isinstance(pnl_est, (int, float)):
                                    pnl_est_eur = (
                                        float(pnl_est)
                                        * float(
                                            mult
                                            if (
                                                isinstance(mult, (int, float))
                                                and mult > 0
                                            )
                                            else 1.0
                                        )
                                        * float(fx)
                                    )
                            except Exception:
                                pnl_est_eur = None
                    except Exception:
                        pass

                closed_records.append(
                    {
                        "id": rec.get("id"),
                        "epic": epic,
                        "strategy": rec.get("strategy"),
                        "instrument": rec.get("instrument"),
                        "direction": direction,
                        "side": rec.get("side"),
                        "entry_time_utc": (
                            rec.get("entry_time_utc")
                            or rec.get("executed_at_utc")
                            or rec.get("entry_candle_ts_utc")
                        ),
                        "closed_at_utc": datetime.utcnow()
                        .replace(tzinfo=timezone.utc)
                        .isoformat(),
                        "reason": reason,
                        "risk_pct": risk_pct_close,
                        "risk_pct_initial": rec.get("risk_pct_initial"),
                        "equity_at_entry": rec.get("equity_at_entry"),
                        "strategy_stop": rec.get("strategy_stop"),
                        "broker_stop": rec.get("broker_stop"),
                        "initial_stop": rec.get("initial_stop"),
                        "ack": ack,
                        "entry_price_est": entry_price,
                        "close_price_est": close_price_est,
                        "qty": float(qty),
                        "pnl_estimate": pnl_est,
                        "pnl_estimate_eur": pnl_est_eur,
                        "pnl_ccy": account_ccy,
                        "broker_accounts": rec.get("broker_accounts"),
                        "live_deal_id": rec.get("live_deal_id"),
                        "demo_deal_id": rec.get("demo_deal_id"),
                        "notified": False,
                    }
                )

            except Exception as e:
                # On any unexpected error, keep trade in open list
                self.stderr.write(f"Error processing trade {rec.get('id')}: {e}")
                remaining.append(rec)

        # Defer writing open_trades until after closed_trades has been updated
        pending_open = list(remaining)

        # Guard: if a record existed in the original ledger but vanished from
        # pending_open (e.g., transient broker glitch mid-run), reinsert the
        # original ledger version when the broker still shows it open. This
        # prevents false auto-heal cycles for trades that were never truly absent.
        try:
            if broker_open_keys is not None and ledger_by_key:
                pending_keys: set[tuple[str, str]] = set()
                for r in pending_open:
                    try:
                        ep_po = _canonical_epic((r or {}).get("epic"))
                        dir_po = (r or {}).get("direction")
                        if not dir_po:
                            side_val_po = (r or {}).get("side")
                            if isinstance(side_val_po, str):
                                sv_po = side_val_po.strip().lower()
                                dir_po = (
                                    "BUY"
                                    if sv_po == "long"
                                    else "SELL" if sv_po == "short" else None
                                )
                        if ep_po and dir_po:
                            pending_keys.add(
                                (str(ep_po).upper(), str(dir_po).strip().upper())
                            )
                    except Exception:
                        continue
                for key_orig, rec_orig in ledger_by_key.items():
                    try:
                        if key_orig in pending_keys:
                            continue
                        # If we closed (or reconciled as closed) a trade in this run, the
                        # broker_open_keys snapshot can be stale (it was captured before
                        # submit/confirm). Do not reinsert such records into pending_open.
                        if key_orig in close_attempt_keys:
                            continue
                        if key_orig in broker_open_keys:
                            pending_open.append(dict(rec_orig))
                    except Exception:
                        continue
        except Exception:
            pass

        # Refresh broker snapshot after potential closes to avoid stale reconciliation
        # This ensures reverse parity checks reflect the post-close broker state.
        try:
            rr_rf = requests.get(
                f"{CAPITAL_BASE}/api/v1/positions",
                headers=hdrs,
                allow_redirects=False,
                timeout=20,
            )
            if rr_rf.ok:
                payload_rf = None
                try:
                    payload_rf = rr_rf.json()
                except Exception:
                    payload_rf = None
                items_rf = []
                if isinstance(payload_rf, dict):
                    items_rf = (
                        payload_rf.get("positions") or payload_rf.get("list") or []
                    )
                elif isinstance(payload_rf, list):
                    items_rf = payload_rf
                s_rf: set[tuple[str, str]] = set()
                m_rf: dict[tuple[str, str], dict] = {}
                for it_rf in items_rf:
                    mkt_rf = (it_rf or {}).get("market") or {}
                    pos_rf = (it_rf or {}).get("position") or it_rf or {}
                    ep2_rf = _canonical_epic(
                        mkt_rf.get("epic") or pos_rf.get("epic") or it_rf.get("epic")
                    )
                    dir2_rf = (
                        (pos_rf.get("direction") or it_rf.get("direction") or "")
                        .strip()
                        .upper()
                    )
                    if ep2_rf and dir2_rf:
                        key_rf = (str(ep2_rf).upper(), dir2_rf)
                        s_rf.add(key_rf)
                        m_rf[key_rf] = {"raw": it_rf, "pos": pos_rf, "mkt": mkt_rf}
                broker_open_keys = s_rf
                broker_open_map = m_rf
        except Exception:
            pass

        # Reverse reconciliation: ensure local ledger includes broker-open positions
        try:
            owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
                settings, "DEFAULT_FROM_EMAIL", None
            )
        except Exception:
            owner = None
        try:
            if broker_open_keys is not None:
                local_keys: set[tuple[str, str]] = set()
                for r in pending_open:
                    try:
                        ep = _canonical_epic((r or {}).get("epic"))
                        direction = (r or {}).get("direction")
                        if not direction:
                            side_val = (r or {}).get("side")
                            if isinstance(side_val, str):
                                sv = side_val.strip().lower()
                                direction = (
                                    "BUY"
                                    if sv == "long"
                                    else "SELL" if sv == "short" else None
                                )
                        if ep and direction:
                            local_keys.add((str(ep).upper(), str(direction).upper()))
                    except Exception:
                        continue
                missing_locally = [k for k in broker_open_keys if k not in local_keys]
                # Apply epic filter if provided
                if epic_filter:
                    missing_locally = [
                        k
                        for k in missing_locally
                        if _canonical_epic(k[0]) in epic_filter
                    ]

                # Exclude positions closed in this run to avoid false broker-only alerts
                # Using the initial broker snapshot (before we submitted close orders)
                # can briefly show a position as broker-only. Filter those out so we
                # neither re-add them to open_trades nor email a false alert.
                try:
                    recently_closed_keys: set[tuple[str, str]] = set()
                    for cr in closed_records or []:
                        ep_cr = _canonical_epic((cr or {}).get("epic"))
                        dir_cr = (cr or {}).get("direction")
                        if not dir_cr:
                            side_val = ((cr or {}).get("side") or "").strip().lower()
                            if side_val == "long":
                                dir_cr = "BUY"
                            elif side_val == "short":
                                dir_cr = "SELL"
                        dir_cr = (dir_cr or "").strip().upper()
                        if ep_cr and dir_cr:
                            recently_closed_keys.add((str(ep_cr).upper(), dir_cr))
                            close_attempt_keys.add((str(ep_cr).upper(), dir_cr))
                    if recently_closed_keys:
                        missing_locally = [
                            k for k in missing_locally if k not in recently_closed_keys
                        ]
                except Exception:
                    pass
                # Also exclude any epic/direction we attempted to close in this run
                try:
                    if close_attempt_keys:
                        missing_locally = [
                            k for k in missing_locally if k not in close_attempt_keys
                        ]
                except Exception:
                    pass
                if missing_locally:
                    # Auto-heal: re-create minimal local records for broker-only open positions
                    # This keeps the local ledger in parity and allows subsequent monitoring runs
                    # to manage trailing stops and exits. Records are flagged for traceability.
                    try:
                        import time as _t

                        healed = 0
                        for ep, d in missing_locally:
                            try:
                                raw = (broker_open_map or {}).get((ep, d), {})
                                pos = (raw or {}).get("pos") or {}
                                mkt = (raw or {}).get("mkt") or {}
                                sz = (
                                    pos.get("size")
                                    or pos.get("dealSize")
                                    or pos.get("quantity")
                                )
                                try:
                                    q = float(sz) if sz is not None else None
                                except Exception:
                                    q = None
                                deal_id = pos.get("dealId") or raw.get("dealId")
                                open_level = (
                                    pos.get("openLevel")
                                    or pos.get("level")
                                    or pos.get("openPrice")
                                    or pos.get("price")
                                )
                                # Prefer broker stopLevel; side-aware sanity check relative to open level
                                stop_level_raw = (
                                    pos.get("stopLevel")
                                    or pos.get("stop")
                                    or pos.get("guaranteedStopLevel")
                                )
                                stop_distance_raw = pos.get("stopDistance") or pos.get(
                                    "guaranteedStopDistance"
                                )
                                stop_level = None
                                # Compute side for sanity checks before using it
                                side_flag = (
                                    "long"
                                    if str(d).strip().upper() == "BUY"
                                    else (
                                        "short"
                                        if str(d).strip().upper() == "SELL"
                                        else None
                                    )
                                )
                                try:
                                    sl = (
                                        float(stop_level_raw)
                                        if stop_level_raw is not None
                                        else None
                                    )
                                except Exception:
                                    sl = None
                                try:
                                    ol = (
                                        float(open_level)
                                        if open_level is not None
                                        else None
                                    )
                                except Exception:
                                    ol = None
                                if sl is not None:
                                    if ol is None:
                                        # If we cannot compare, accept the broker-provided stop level
                                        stop_level = sl
                                    else:
                                        # For longs, stop should be below entry; for shorts, above entry
                                        if side_flag == "long" and sl < ol:
                                            stop_level = sl
                                        elif side_flag == "short" and sl > ol:
                                            stop_level = sl
                                        else:
                                            # Inconsistent broker stop vs entry; drop it so UI/backend don't mislabel risk
                                            stop_level = None
                                if stop_level is None:
                                    try:
                                        sd = (
                                            float(stop_distance_raw)
                                            if stop_distance_raw is not None
                                            else None
                                        )
                                    except Exception:
                                        sd = None
                                    if (
                                        sd is not None
                                        and ol is not None
                                        and side_flag in ("long", "short")
                                    ):
                                        stop_level = (
                                            (ol - sd)
                                            if side_flag == "long"
                                            else (ol + sd)
                                        )
                                # Derive entry/open timestamps from broker payload when available
                                entry_time_iso = None
                                entry_candle_iso = None
                                try:
                                    raw_dt = (
                                        pos.get("createdDateUTC")
                                        or pos.get("createdDate")
                                        or pos.get("openDate")
                                        or pos.get("openTime")
                                        or pos.get("timestamp")
                                    )
                                    if isinstance(raw_dt, (int, float)):
                                        from datetime import (
                                            datetime as _dt,
                                            timezone as _tz,
                                        )

                                        dt = _dt.fromtimestamp(
                                            float(raw_dt)
                                            / (1000.0 if float(raw_dt) > 1e12 else 1.0),
                                            tz=_tz.utc,
                                        )
                                        entry_time_iso = dt.isoformat()
                                    elif isinstance(raw_dt, str) and raw_dt:
                                        s = raw_dt.strip()
                                        # Normalize missing zone to UTC
                                        if "Z" in s or "+" in s or s.endswith("Z"):
                                            pass
                                        else:
                                            s += "+00:00"
                                        from datetime import (
                                            datetime as _dt,
                                            timezone as _tz,
                                        )

                                        try:
                                            dt = _dt.fromisoformat(
                                                s.replace("Z", "+00:00")
                                            )
                                            if dt.tzinfo is None:
                                                dt = dt.replace(tzinfo=_tz.utc)
                                            entry_time_iso = dt.astimezone(
                                                _tz.utc
                                            ).isoformat()
                                        except Exception:
                                            entry_time_iso = None
                                    if entry_time_iso:
                                        day = entry_time_iso.split("T")[0]
                                        entry_candle_iso = f"{day}T00:00:00+00:00"
                                except Exception:
                                    entry_time_iso = None
                                    entry_candle_iso = None

                                # Fallback: if broker did not provide entry times or open level,
                                # use latest daily candle as a provisional entry reference so UI
                                # can compute returns immediately.
                                entry_px_fallback = None
                                entry_vol_fallback = None
                                try:
                                    need_fallback = (
                                        (entry_time_iso is None)
                                        or (entry_candle_iso is None)
                                        or (open_level is None)
                                    )
                                    if need_fallback:
                                        df0 = fetch_last_n_day_candles(
                                            epic=str(ep).upper(),
                                            token_headers=headers,
                                            max_n=2,
                                            debug=False,
                                        )
                                        df0 = _maybe_merge_partial_today(
                                            df0,
                                            str(ep).upper(),
                                            headers,
                                            tz_name="UTC",
                                            intraday_resolution="HOUR",
                                            debug=False,
                                        )
                                        if df0 is not None and len(df0) > 0:
                                            idx0 = df0.index
                                            try:
                                                ts_last = (
                                                    idx0[-1]
                                                    .to_pydatetime()
                                                    .astimezone(timezone.utc)
                                                )
                                            except Exception:
                                                ts_last = idx0[-1]
                                            day = str(ts_last).split("T")[0]
                                            if entry_time_iso is None:
                                                entry_time_iso = f"{day}T00:00:00+00:00"
                                            if entry_candle_iso is None:
                                                entry_candle_iso = (
                                                    f"{day}T00:00:00+00:00"
                                                )
                                            try:
                                                entry_px_fallback = float(
                                                    df0["close"].iloc[-1]
                                                )
                                            except Exception:
                                                entry_px_fallback = None
                                            try:
                                                entry_vol_fallback = float(
                                                    df0["volume"].iloc[-1]
                                                )
                                            except Exception:
                                                entry_vol_fallback = None
                                except Exception:
                                    entry_px_fallback = None
                                    entry_vol_fallback = None

                                rec_rec = {
                                    "id": deal_id or f"local-recover-{int(_t.time())}",
                                    "source": "auto.heal",
                                    "strategy": "Volume Second Entry",
                                    "epic": _canonical_epic(str(ep)),
                                    "instrument": {
                                        "epic": str(ep).upper(),
                                        "symbol": mkt.get("symbol") or mkt.get("name"),
                                        "name": mkt.get("name") or mkt.get("symbol"),
                                    },
                                    "direction": str(d).strip().upper(),
                                    "side": side_flag,
                                    "size": q if q is not None else 1.0,
                                    "risk_pct": None,
                                    "entry_time_utc": entry_time_iso
                                    or datetime.utcnow()
                                    .replace(tzinfo=timezone.utc)
                                    .isoformat(),
                                    "entry_candle_ts_utc": entry_candle_iso,
                                    "entry_price_est": (
                                        float(open_level)
                                        if open_level is not None
                                        else (
                                            float(entry_px_fallback)
                                            if entry_px_fallback is not None
                                            else None
                                        )
                                    ),
                                    # Leave entry_volume unset so it can be backfilled from the
                                    # entry-day candle during normal processing; using the
                                    # latest candle volume here breaks vol-exit semantics.
                                    "entry_volume": None,
                                    "stop": (
                                        float(stop_level)
                                        if stop_level is not None
                                        else None
                                    ),
                                    "broker_stop": (
                                        float(stop_level)
                                        if stop_level is not None
                                        else None
                                    ),
                                    "initial_stop": (
                                        float(stop_level)
                                        if stop_level is not None
                                        else None
                                    ),
                                    "strategy_stop": (
                                        float(stop_level)
                                        if stop_level is not None
                                        else None
                                    ),
                                    "check_minute_utc": _now_minute_utc(),
                                    "dry_run": False,
                                    "recovered_broker_only": True,
                                }
                                # If the trade existed locally earlier in the run, reuse its
                                # richer metadata so we don't drop trailing/initial stop context.
                                _merge_existing_metadata(
                                    rec_rec,
                                    _canonical_epic(str(ep)),
                                    str(d).strip().upper(),
                                )
                                try:
                                    if (
                                        rec_rec.get("strategy_stop") is None
                                        and rec_rec.get("initial_stop") is not None
                                    ):
                                        rec_rec["strategy_stop"] = rec_rec.get(
                                            "initial_stop"
                                        )
                                    if (
                                        rec_rec.get("initial_stop") is None
                                        and rec_rec.get("strategy_stop") is not None
                                    ):
                                        rec_rec["initial_stop"] = rec_rec.get(
                                            "strategy_stop"
                                        )
                                    if (
                                        rec_rec.get("stop") is None
                                        and rec_rec.get("initial_stop") is not None
                                    ):
                                        rec_rec["stop"] = rec_rec.get("initial_stop")
                                    if (
                                        rec_rec.get("broker_stop") is None
                                        and rec_rec.get("stop") is not None
                                    ):
                                        rec_rec["broker_stop"] = rec_rec.get("stop")
                                except Exception:
                                    pass
                                try:
                                    rp = _risk_pct_from(
                                        rec_rec.get("entry_price_est"),
                                        rec_rec.get("initial_stop"),
                                        rec_rec.get("size"),
                                        equity_hint,
                                        default=0.01,
                                    )
                                    if rp is not None:
                                        rec_rec["risk_pct"] = float(rp)
                                        rec_rec["risk_pct_initial"] = float(rp)
                                except Exception:
                                    pass
                                try:
                                    if (
                                        rec_rec.get("risk_pct_initial") is None
                                        and rec_rec.get("risk_pct") is not None
                                    ):
                                        rec_rec["risk_pct_initial"] = rec_rec.get(
                                            "risk_pct"
                                        )
                                except Exception:
                                    pass
                                pending_open.append(rec_rec)
                                healed += 1
                            except Exception:
                                continue
                        if healed:
                            try:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"Recovered {healed} broker-only positions → appended into open_trades"
                                    )
                                )
                            except Exception:
                                pass
                        try:
                            # Recompute missing set after auto-heal so we only alert on
                            # positions that truly remain absent locally.
                            local_keys_after_heal: set[tuple[str, str]] = set()
                            for r in pending_open:
                                try:
                                    ep = _canonical_epic((r or {}).get("epic"))
                                    direction = (r or {}).get("direction")
                                    if not direction:
                                        side_val = (r or {}).get("side")
                                        if isinstance(side_val, str):
                                            sv = side_val.strip().lower()
                                            direction = (
                                                "BUY"
                                                if sv == "long"
                                                else "SELL" if sv == "short" else None
                                            )
                                    if ep and direction:
                                        local_keys_after_heal.add(
                                            (str(ep).upper(), str(direction).upper())
                                        )
                                except Exception:
                                    continue
                            missing_locally = [
                                k
                                for k in broker_open_keys
                                if k not in local_keys_after_heal
                            ]
                            if epic_filter:
                                missing_locally = [
                                    k
                                    for k in missing_locally
                                    if _canonical_epic(k[0]) in epic_filter
                                ]
                            try:
                                recently_closed_keys = set()
                                for cr in closed_records or []:
                                    ep_cr = _canonical_epic((cr or {}).get("epic"))
                                    dir_cr = (cr or {}).get("direction")
                                    if not dir_cr:
                                        side_val = (
                                            ((cr or {}).get("side") or "")
                                            .strip()
                                            .lower()
                                        )
                                        if side_val == "long":
                                            dir_cr = "BUY"
                                        elif side_val == "short":
                                            dir_cr = "SELL"
                                    dir_cr = (dir_cr or "").strip().upper()
                                    if ep_cr and dir_cr:
                                        recently_closed_keys.add(
                                            (str(ep_cr).upper(), dir_cr)
                                        )
                                if recently_closed_keys:
                                    missing_locally = [
                                        k
                                        for k in missing_locally
                                        if k not in recently_closed_keys
                                    ]
                            except Exception:
                                pass
                        except Exception:
                            pass
                    except Exception:
                        pass
                    if (not dry) and owner and missing_locally:
                        try:
                            from django.core.mail import send_mail

                            lines = []
                            for ep, d in missing_locally:
                                raw = (broker_open_map or {}).get((ep, d), {})
                                pos = (raw or {}).get("pos") or {}
                                sz = (
                                    pos.get("size")
                                    or pos.get("dealSize")
                                    or pos.get("quantity")
                                )
                                lines.append(f"{ep} {d} size={sz}")
                            body = (
                                "Broker shows open positions not present in local open_trades:\n\n"
                                + "\n".join(lines)
                            )
                            send_mail(
                                "Parity alert: broker-only open positions",
                                body,
                                None,
                                [owner],
                                fail_silently=True,
                            )
                        except Exception:
                            pass
        except Exception:
            pass

        # Live reverse reconciliation (alert-only): report LIVE-open positions
        # that are not represented in the local pending ledger.
        try:
            if live_open_keys is not None:
                local_live_keys: set[tuple[str, str]] = set()
                for r in pending_open:
                    try:
                        meta_live = self._get_live_account_meta(r)
                    except Exception:
                        meta_live = None
                    if not isinstance(meta_live, dict):
                        continue
                    ep_l = _canonical_epic((r or {}).get("epic"))
                    dir_l = (r or {}).get("direction")
                    if not dir_l:
                        side_l = (r or {}).get("side")
                        if isinstance(side_l, str):
                            sv_l = side_l.strip().lower()
                            dir_l = (
                                "BUY"
                                if sv_l == "long"
                                else "SELL" if sv_l == "short" else None
                            )
                    if ep_l and dir_l:
                        local_live_keys.add(
                            (str(ep_l).upper(), str(dir_l).strip().upper())
                        )

                live_missing_locally = [
                    k for k in live_open_keys if k not in local_live_keys
                ]
                if epic_filter:
                    live_missing_locally = [
                        k
                        for k in live_missing_locally
                        if _canonical_epic(k[0]) in epic_filter
                    ]
                try:
                    if close_attempt_keys:
                        live_missing_locally = [
                            k
                            for k in live_missing_locally
                            if k not in close_attempt_keys
                        ]
                except Exception:
                    pass

                if (not dry) and owner and live_missing_locally:
                    try:
                        from django.core.mail import send_mail

                        lines = []
                        for ep, d in live_missing_locally:
                            raw = (live_open_map or {}).get((ep, d), {})
                            pos = (raw or {}).get("pos") or {}
                            did = pos.get("dealId")
                            sz = (
                                pos.get("size")
                                or pos.get("dealSize")
                                or pos.get("quantity")
                            )
                            lines.append(f"{ep} {d} size={sz} dealId={did}")
                        body = (
                            "LIVE broker shows open positions not present in local open_trades:\n\n"
                            + "\n".join(lines)
                        )
                        send_mail(
                            "Parity alert: LIVE broker-only open positions",
                            body,
                            None,
                            [owner],
                            fail_silently=True,
                        )
                    except Exception:
                        pass
        except Exception:
            pass

        # Append closed trades history and notify (capture post-close equity when possible)
        if dry and closed_records:
            try:
                self.stdout.write(
                    self.style.WARNING(
                        f"Dry-run: skipping closed/open file writes and emails ({len(closed_records)} close action(s) detected)."
                    )
                )
            except Exception:
                pass
            closed_records = []

        if closed_records:
            equity_at_close = None
            # Refresh account snapshot after closing positions to reflect realized PnL
            try:
                call_command("account_snapshot")
            except Exception as e:
                self.stderr.write(f"Account snapshot refresh failed: {e}")
            try:
                snap_path = os.path.join(str(base_dir), "data", "account_snapshot.json")
                if os.path.exists(snap_path):
                    with open(snap_path, "r", encoding="utf-8") as sf:
                        snap = json.load(sf) or {}
                    try:
                        eq = float(snap.get("equity"))
                        if math.isfinite(eq) and eq > 0:
                            equity_at_close = eq
                    except Exception:
                        equity_at_close = None
            except Exception:
                equity_at_close = None
            if isinstance(equity_at_close, (int, float)):
                for cr in closed_records:
                    cr["equity_at_close"] = float(equity_at_close)

            history = []
            if os.path.exists(closed_path):
                try:
                    with open(closed_path, "r", encoding="utf-8") as cf:
                        history = json.load(cf) or []
                    if not isinstance(history, list):
                        history = []
                except Exception:
                    history = []
            # Avoid duplicating entries if a trade was already appended earlier (e.g. when a
            # closed trade lingered in open_trades due to a transient bug and is reconciled again).
            try:
                existing_ids: set[str] = set()
                for h in history:
                    try:
                        hid = (h or {}).get("id")
                        if hid is not None:
                            existing_ids.add(str(hid))
                    except Exception:
                        continue
                filtered: List[Dict[str, Any]] = []
                for cr in closed_records:
                    try:
                        cid = (cr or {}).get("id")
                        if cid is not None:
                            sid = str(cid)
                            if sid in existing_ids:
                                continue
                            existing_ids.add(sid)
                    except Exception:
                        pass
                    filtered.append(cr)
                closed_records = filtered
            except Exception:
                pass
            if closed_records:
                history.extend(closed_records)
                try:
                    # Atomic write for closed_trades
                    _tmp = closed_path + ".tmp"
                    with open(_tmp, "w", encoding="utf-8") as cf:
                        json.dump(history[-1000:], cf, indent=2)
                    os.replace(_tmp, closed_path)
                    self.stdout.write(
                        self.style.SUCCESS(
                            f"Closed trades appended → {closed_path} (+{len(closed_records)})"
                        )
                    )
                except Exception as e:
                    self.stderr.write(f"Failed to write {closed_path}: {e}")

                # Notify subscribers about exits (volume or max-hold only)
                try:
                    self._notify_exit_subscribers(closed_records)
                except Exception as e:
                    self.stderr.write(f"Exit email notify failed: {e}")

                # Update instrument stats snapshot for UI/analytics
                try:
                    stats_path = os.path.join(
                        str(base_dir), "data", "instrument_stats.json"
                    )
                    ok, msg = update_instrument_stats(closed_path, stats_path)
                    if ok:
                        try:
                            self.stdout.write(self.style.SUCCESS(msg))
                        except Exception:
                            pass
                    else:
                        self.stderr.write(msg)
                except Exception as e:
                    self.stderr.write(f"Instrument stats update failed: {e}")

        # Final safety guard: if broker was unavailable and no closes were recorded,
        # do not shrink the open set on this run to avoid unintended drops.
        try:
            if (
                (not closed_records)
                and (broker_open_keys is None)
                and (len(pending_open) < len(open_trades))
            ):
                try:
                    self.stdout.write(
                        self.style.WARNING(
                            "Guard: broker unavailable; retaining existing open_trades to avoid unintended drop"
                        )
                    )
                except Exception:
                    pass
                pending_open = list(open_trades)
        except Exception:
            pass

        # Finally persist open_trades (atomic)
        if dry:
            try:
                self.stdout.write(
                    self.style.WARNING(
                        "Dry-run: skipping open_trades write and all notifications."
                    )
                )
            except Exception:
                pass
        else:
            try:
                _tmp_open = open_path + ".tmp"
                with open(_tmp_open, "w", encoding="utf-8") as f:
                    json.dump(pending_open, f, indent=2)
                os.replace(_tmp_open, open_path)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Open trades updated → {open_path} (remaining: {len(pending_open)})"
                    )
                )
            except Exception as e:
                self.stderr.write(f"Failed to write {open_path}: {e}")

    def _get_live_account_meta(self, rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return live broker metadata only for dual-write trades."""
        from core.live_mirror_state import journal_live_metadata

        journal = journal_live_metadata(
            rec, getattr(settings, "BASE_DIR", None) or os.getcwd()
        )
        if journal is not None:
            rec.setdefault("broker_accounts", {})["live"] = journal
            return journal if journal.get("enabled") else None
        try:
            targets = get_trade_write_targets()
            live_enabled = any((t or {}).get("name") == "live" for t in (targets or []))
            if not live_enabled:
                return None
        except Exception:
            return None
        try:
            ba = rec.get("broker_accounts") if isinstance(rec, dict) else None
            if isinstance(ba, dict):
                live = ba.get("live")
                if isinstance(live, dict):
                    did = live.get("deal_id")
                    if isinstance(did, str) and did:
                        return live
                    # Keep live mirror requirement even when deal_id is missing.
                    # We can resolve by epic+direction at close-time.
                    if bool(live.get("enabled")):
                        return live
            did2 = rec.get("live_deal_id") if isinstance(rec, dict) else None
            if isinstance(did2, str) and did2:
                return {"deal_id": did2}
            # Preserve pending live retries even when legacy records miss live metadata.
            if bool((rec or {}).get("live_close_pending")) or bool(
                (rec or {}).get("demo_closed_at_utc")
            ):
                return {}
        except Exception:
            return None
        return None

    def _resolve_live_close_target(
        self,
        rec: Dict[str, Any],
        close_direction: str,
        debug: bool,
    ) -> Tuple[bool, Optional[str], Optional[float], str, Optional[Dict[str, str]]]:
        """
        Resolve a LIVE dealId for close safely:
          1) Prefer stored live dealId when still open.
          2) Else resolve by epic+open-direction; require exactly one match.
          3) If no match, treat as already closed.
        """
        meta = self._get_live_account_meta(rec)
        if isinstance(meta, dict) and meta.get("open_outcome_unknown"):
            return False, None, None, "live_open_outcome_unresolved", None
        epic_raw = rec.get("epic") or (rec.get("instrument") or {}).get("epic") or ""
        epic = _canonical_epic(str(epic_raw))
        if not epic:
            return False, None, None, "missing_live_epic", None

        open_direction = (rec.get("direction") or "").strip().upper()
        if open_direction not in {"BUY", "SELL"}:
            side = (rec.get("side") or "").strip().lower()
            if side == "long":
                open_direction = "BUY"
            elif side == "short":
                open_direction = "SELL"
        if open_direction not in {"BUY", "SELL"}:
            # Fall back to inverse of close direction.
            open_direction = (
                "BUY" if str(close_direction).strip().upper() == "SELL" else "SELL"
            )

        try:
            hdrs = build_trade_headers(LIVE_CAPITAL_BASE, debug=debug)
        except Exception as e:
            return False, None, None, f"live_header_error:{e}", None
        stored_deal_id = None
        try:
            meta = self._get_live_account_meta(rec)
            if isinstance(meta, dict):
                did0 = meta.get("deal_id")
                if isinstance(did0, str) and did0:
                    stored_deal_id = did0
        except Exception:
            stored_deal_id = None
        return self._resolve_close_target_from_positions(
            base_url=LIVE_CAPITAL_BASE,
            headers=hdrs,
            epic=epic,
            open_direction=open_direction,
            stored_deal_id=stored_deal_id,
            account_name="live",
        )

    def _close_failure_already_notified(self, rec: Optional[Dict[str, Any]]) -> bool:
        return isinstance(rec, dict) and bool(rec.get("close_failure_notified_utc"))

    def _mark_close_failure_notified(
        self,
        rec: Optional[Dict[str, Any]],
        *,
        reason: str,
        scope: str,
    ) -> None:
        if not isinstance(rec, dict):
            return
        rec["close_failure_notified_utc"] = (
            datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()
        )
        rec["close_failure_notified_reason"] = str(reason or "")
        rec["close_failure_notified_scope"] = str(scope or "close")

    def _notify_close_failure_once(
        self,
        *,
        rec: Optional[Dict[str, Any]],
        epic: str,
        subject: str,
        text: str,
        reason: str,
        scope: str,
    ) -> bool:
        try:
            if self._close_failure_already_notified(rec):
                return False
            owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
                settings, "DEFAULT_FROM_EMAIL", None
            )
            if not owner:
                return False
            from django.core.mail import send_mail

            send_mail(subject, text, None, [owner], fail_silently=True)
            self._mark_close_failure_notified(rec, reason=reason, scope=scope)
            return True
        except Exception:
            return False

    def _notify_parallel_close_failure_once(
        self,
        *,
        rec: Optional[Dict[str, Any]],
        epic: str,
        order: Dict[str, Any],
        reason: str,
        demo_result: Dict[str, Any],
        live_result: Dict[str, Any],
    ) -> bool:
        txt = (
            f"Parallel demo/live close incomplete for {epic}.\n"
            f"Reason: {reason}\n"
            f"Order: {order}\n"
            f"Demo: {demo_result}\n"
            f"Live: {live_result}\n"
        )
        return self._notify_close_failure_once(
            rec=rec,
            epic=epic,
            subject="Close failure alert",
            text=txt,
            reason=str(reason or ""),
            scope="parallel",
        )

    def _notify_live_mirror_close_failure(
        self,
        epic: str,
        order: Dict[str, Any],
        reason: str,
        rec: Optional[Dict[str, Any]] = None,
    ) -> bool:
        try:
            txt = (
                f"Live mirror close failed for {epic}.\n"
                f"Order: {order}\n"
                f"Reason: {reason}\n"
            )
            return self._notify_close_failure_once(
                rec=rec,
                epic=epic,
                subject="Live mirror close failure alert",
                text=txt,
                reason=reason,
                scope="live",
            )
        except Exception:
            return False

    def _close_result(
        self,
        *,
        account: str,
        ok: bool,
        status: str,
        message: str,
        required: bool = True,
        ack: Optional[Dict[str, Any]] = None,
        fill_price: Optional[float] = None,
        deal_id: Optional[str] = None,
        still_open_after: Optional[bool] = None,
        closed_at_utc: Optional[str] = None,
        confirm_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        return {
            "account": account,
            "required": bool(required),
            "ok": bool(ok),
            "status": str(status or ""),
            "message": str(message or status or ""),
            "ack": ack if isinstance(ack, dict) else None,
            "fill_price": fill_price if isinstance(fill_price, (int, float)) else None,
            "deal_id": deal_id if isinstance(deal_id, str) and deal_id else None,
            "still_open_after": (
                still_open_after if isinstance(still_open_after, bool) else None
            ),
            "closed_at_utc": (
                closed_at_utc
                if isinstance(closed_at_utc, str) and closed_at_utc
                else None
            ),
            "confirm_status": (
                confirm_status
                if isinstance(confirm_status, str) and confirm_status
                else None
            ),
        }

    def _fetch_position_by_deal_id(
        self,
        *,
        base_url: str,
        headers: Dict[str, str],
        deal_id: Optional[str],
        account_name: str,
    ) -> Tuple[Optional[Dict[str, Any]], str]:
        if not (isinstance(deal_id, str) and deal_id):
            return None, f"{account_name}_missing_deal_id"
        try:
            rr = requests.get(
                broker_url(base_url, "positions", deal_id),
                headers=headers,
                allow_redirects=False,
                timeout=20,
            )
        except Exception as e:
            return None, f"{account_name}_position_lookup_error:{e}"
        if rr.ok:
            try:
                payload = rr.json() or {}
            except Exception as e:
                return None, f"{account_name}_position_lookup_json_error:{e}"
            if isinstance(payload, dict):
                return payload, f"{account_name}_position_lookup_ok"
            return None, f"{account_name}_position_lookup_invalid_payload"
        try:
            payload = rr.json() or {}
            err_code = str(payload.get("errorCode") or "").strip()
        except Exception:
            err_code = ""
        if rr.status_code in {400, 404} or err_code in {
            "error.position.notfound",
            "error.invalid.position",
        }:
            return None, f"{account_name}_position_not_found"
        return None, f"{account_name}_position_lookup_http_{rr.status_code}"

    def _resolve_close_target_from_positions(
        self,
        *,
        base_url: str,
        headers: Dict[str, str],
        epic: str,
        open_direction: str,
        stored_deal_id: Optional[str],
        account_name: str,
    ) -> Tuple[bool, Optional[str], Optional[float], str, Optional[Dict[str, str]]]:
        if isinstance(stored_deal_id, str) and stored_deal_id:
            payload, lookup_status = self._fetch_position_by_deal_id(
                base_url=base_url,
                headers=headers,
                deal_id=stored_deal_id,
                account_name=account_name,
            )
            if isinstance(payload, dict):
                pos = (payload or {}).get("position") or payload or {}
                mkt = (payload or {}).get("market") or {}
                ep2 = _canonical_epic(
                    mkt.get("epic") or pos.get("epic") or payload.get("epic")
                )
                dir2 = (
                    (pos.get("direction") or payload.get("direction") or "")
                    .strip()
                    .upper()
                )
                q2 = pos.get("size") or pos.get("dealSize") or pos.get("quantity")
                try:
                    q2f = float(q2)
                except Exception:
                    q2f = None
                if (not epic or str(ep2 or "").upper() == str(epic).upper()) and (
                    not open_direction or dir2 == open_direction
                ):
                    return (
                        True,
                        stored_deal_id,
                        q2f,
                        f"{account_name}_resolved_by_direct_deal_lookup",
                        headers,
                    )
            elif lookup_status not in {f"{account_name}_position_not_found"}:
                return False, stored_deal_id, None, lookup_status, headers

        try:
            rr = requests.get(
                f"{base_url}/api/v1/positions",
                headers=headers,
                allow_redirects=False,
                timeout=20,
            )
            if not rr.ok:
                return (
                    False,
                    None,
                    None,
                    f"{account_name}_positions_http_{rr.status_code}",
                    headers,
                )
            payload = rr.json() or {}
            items = (
                payload.get("positions") or payload.get("list") or payload
                if isinstance(payload, list)
                else []
            )
        except Exception as e:
            return False, None, None, f"{account_name}_positions_error:{e}", headers

        matches: List[Dict[str, Any]] = []
        for it in items or []:
            mkt = (it or {}).get("market") or {}
            pos = (it or {}).get("position") or it or {}
            ep2 = _canonical_epic(mkt.get("epic") or pos.get("epic") or it.get("epic"))
            if str(ep2 or "").upper() != str(epic).upper():
                continue
            dir2 = (pos.get("direction") or it.get("direction") or "").strip().upper()
            if open_direction and dir2 != open_direction:
                continue
            did2 = pos.get("dealId") or it.get("dealId")
            q2 = pos.get("size") or pos.get("dealSize") or pos.get("quantity")
            try:
                q2f = float(q2)
            except Exception:
                q2f = None
            matches.append({"deal_id": did2, "size": q2f})

        if isinstance(stored_deal_id, str) and stored_deal_id:
            for m in matches:
                if str(m.get("deal_id") or "") == stored_deal_id:
                    return (
                        True,
                        stored_deal_id,
                        m.get("size"),
                        f"{account_name}_resolved_by_stored_deal_id",
                        headers,
                    )

        if len(matches) == 0:
            return False, None, None, f"{account_name}_already_closed", headers
        if len(matches) > 1:
            return (
                False,
                None,
                None,
                f"{account_name}_close_ambiguous_multiple_matches",
                headers,
            )

        did = matches[0].get("deal_id")
        if not (isinstance(did, str) and did):
            return (
                False,
                None,
                matches[0].get("size"),
                f"{account_name}_missing_deal_id_on_match",
                headers,
            )
        return (
            True,
            did,
            matches[0].get("size"),
            f"{account_name}_resolved_by_epic_direction",
            headers,
        )

    def _extract_fill_price_from_ack(
        self,
        *,
        base_url: str,
        headers: Dict[str, str],
        ack: Optional[Dict[str, Any]],
    ) -> Tuple[Optional[float], Optional[str]]:
        fill_price = None
        confirm_status = None
        try:
            deal_ref = (ack or {}).get("dealReference")
            if not deal_ref:
                st = (ack or {}).get("confirm_status")
                if isinstance(st, str) and st:
                    confirm_status = st.strip().upper()
                return None, confirm_status
            conf_url = broker_url(base_url, "confirms", deal_ref)
            for attempt in range(1, 6):
                r = requests.get(
                    conf_url, headers=headers, allow_redirects=False, timeout=20
                )
                if r.ok:
                    try:
                        cj = r.json() or {}
                    except Exception:
                        cj = {}
                    try:
                        ad0 = (cj.get("affectedDeals") or [])[0] or {}
                    except Exception:
                        ad0 = {}
                    for src in (ad0, cj):
                        for key in ("level", "price", "closeLevel", "closePrice"):
                            try:
                                val = src.get(key)
                                if val is not None:
                                    fill_price = float(val)
                                    break
                            except Exception:
                                pass
                        if fill_price is not None:
                            break
                    try:
                        st = (
                            (cj.get("dealStatus") or cj.get("status") or "")
                            .strip()
                            .upper()
                        )
                    except Exception:
                        st = ""
                    if st:
                        confirm_status = st
                    if confirm_status is not None and fill_price is not None:
                        break
                try:
                    import time as _t

                    _t.sleep(0.25 * attempt)
                except Exception:
                    pass
        except Exception:
            fill_price = None
        if confirm_status is None:
            try:
                st = (ack or {}).get("confirm_status")
                if isinstance(st, str) and st:
                    confirm_status = st.strip().upper()
            except Exception:
                confirm_status = None
        return fill_price, confirm_status

    def _position_still_open(
        self,
        *,
        base_url: str,
        headers: Dict[str, str],
        epic: Any,
        open_direction: str,
        deal_id: Optional[str],
    ) -> Optional[bool]:
        if isinstance(deal_id, str) and deal_id:
            payload, lookup_status = self._fetch_position_by_deal_id(
                base_url=base_url,
                headers=headers,
                deal_id=deal_id,
                account_name="position",
            )
            if isinstance(payload, dict):
                pos = (payload or {}).get("position") or payload or {}
                mkt = (payload or {}).get("market") or {}
                ep2 = _canonical_epic(
                    mkt.get("epic") or pos.get("epic") or payload.get("epic")
                )
                dir2 = (
                    (pos.get("direction") or payload.get("direction") or "")
                    .strip()
                    .upper()
                )
                if (not epic or str(ep2 or "").upper() == str(epic).upper()) and (
                    not open_direction or dir2 == open_direction
                ):
                    return True
            elif lookup_status == "position_position_not_found":
                return False
            elif lookup_status.startswith("position_position_lookup_"):
                return None
        try:
            rr = requests.get(
                f"{base_url}/api/v1/positions",
                headers=headers,
                allow_redirects=False,
                timeout=20,
            )
            if not rr.ok:
                return None
            payload = rr.json() or {}
            items = (
                payload.get("positions") or payload.get("list") or payload
                if isinstance(payload, list)
                else []
            )
        except Exception:
            return None

        epic_up = str(epic or "").upper()
        for it in items or []:
            mkt = (it or {}).get("market") or {}
            pos = (it or {}).get("position") or it or {}
            did = pos.get("dealId") or it.get("dealId")
            ep2 = mkt.get("epic") or pos.get("epic") or it.get("epic")
            dir2 = (pos.get("direction") or it.get("direction") or "").strip().upper()
            if (
                isinstance(deal_id, str)
                and deal_id
                and isinstance(did, str)
                and did == deal_id
            ):
                return True
            if (
                str(ep2 or "").upper() == epic_up
                and open_direction
                and dir2 == open_direction
            ):
                return True
        return False

    def _resolve_demo_close_target(
        self,
        rec: Dict[str, Any],
        close_direction: str,
        headers: Dict[str, str],
        debug: bool,
    ) -> Tuple[bool, Optional[str], Optional[float], str, Optional[Dict[str, str]]]:
        del debug
        epic_raw = rec.get("epic") or (rec.get("instrument") or {}).get("epic") or ""
        epic = _canonical_epic(str(epic_raw))
        if not epic:
            return False, None, None, "missing_demo_epic", headers

        open_direction = (rec.get("direction") or "").strip().upper()
        if open_direction not in {"BUY", "SELL"}:
            side = (rec.get("side") or "").strip().lower()
            if side == "long":
                open_direction = "BUY"
            elif side == "short":
                open_direction = "SELL"
        if open_direction not in {"BUY", "SELL"}:
            open_direction = (
                "BUY" if str(close_direction).strip().upper() == "SELL" else "SELL"
            )

        stored_deal_id = None
        did1 = rec.get("demo_deal_id")
        if isinstance(did1, str) and did1:
            stored_deal_id = did1
        else:
            did2 = rec.get("id")
            if isinstance(did2, str) and did2 and not did2.startswith("local-"):
                stored_deal_id = did2

        return self._resolve_close_target_from_positions(
            base_url=CAPITAL_BASE,
            headers=headers,
            epic=epic,
            open_direction=open_direction,
            stored_deal_id=stored_deal_id,
            account_name="demo",
        )

    def _close_demo_position(
        self,
        rec: Dict[str, Any],
        close_direction: str,
        headers: Dict[str, str],
        debug: bool,
    ) -> Dict[str, Any]:
        if bool((rec or {}).get("demo_closed_at_utc")) and not bool(
            (rec or {}).get("demo_close_pending")
        ):
            return self._close_result(
                account="demo",
                ok=True,
                status="already_recorded_closed",
                message="demo_already_recorded_closed",
                closed_at_utc=str((rec or {}).get("demo_closed_at_utc") or ""),
            )

        resolved_ok, deal_id, resolved_size, resolved_msg, hdrs = (
            self._resolve_demo_close_target(
                rec=rec,
                close_direction=close_direction,
                headers=dict(headers or {}),
                debug=debug,
            )
        )
        if not resolved_ok and resolved_msg == "demo_already_closed":
            return self._close_result(
                account="demo",
                ok=True,
                status="already_closed",
                message="demo_already_closed",
                deal_id=deal_id,
                closed_at_utc=datetime.utcnow()
                .replace(tzinfo=timezone.utc)
                .isoformat(),
            )
        if not resolved_ok and resolved_msg != "demo_missing_deal_id_on_match":
            return self._close_result(
                account="demo",
                ok=False,
                status="error",
                message=str(resolved_msg or "demo_close_target_unresolved"),
                deal_id=deal_id,
            )

        epic = rec.get("epic") or (rec.get("instrument") or {}).get("epic")
        open_direction = (rec.get("direction") or "").strip().upper()
        if open_direction not in {"BUY", "SELL"}:
            open_direction = (
                "BUY" if str(close_direction).strip().upper() == "SELL" else "SELL"
            )
        try:
            qty = float(resolved_size or rec.get("size") or 0.0)
        except Exception:
            qty = 0.0
        if qty <= 0:
            return self._close_result(
                account="demo",
                ok=False,
                status="error",
                message="invalid_demo_size",
                deal_id=deal_id,
            )

        order = {
            "epic": epic,
            "direction": close_direction,
            "size": round(float(qty), 6),
            "orderType": "MARKET",
            "forceOpen": False,
            "guaranteedStop": False,
            "expiry": "-",
        }
        if isinstance(deal_id, str) and deal_id:
            order["dealId"] = deal_id
        ok_close, ack, err_close, hdrs_used = submit_close_order(
            CAPITAL_BASE,
            order,
            deal_id=deal_id if isinstance(deal_id, str) and deal_id else None,
            allow_post_fallback_on_delete_failure=True,
            debug=debug,
            headers=hdrs,
        )
        if not ok_close:
            return self._close_result(
                account="demo",
                ok=False,
                status="submit_failed",
                message=str(err_close or "demo_close_failed"),
                ack=ack if isinstance(ack, dict) else None,
                deal_id=deal_id,
            )
        fill_price, confirm_status = self._extract_fill_price_from_ack(
            base_url=CAPITAL_BASE,
            headers=hdrs_used,
            ack=ack,
        )
        if confirm_status in {"REJECTED", "FAILED", "ERROR"}:
            return self._close_result(
                account="demo",
                ok=False,
                status="confirm_rejected",
                message=f"demo_close_{str(confirm_status).lower()}",
                ack=ack,
                fill_price=fill_price,
                deal_id=deal_id,
                confirm_status=confirm_status,
            )
        still_open_after = self._position_still_open(
            base_url=CAPITAL_BASE,
            headers=hdrs_used,
            epic=epic,
            open_direction=open_direction,
            deal_id=deal_id,
        )
        if still_open_after is None or still_open_after:
            return self._close_result(
                account="demo",
                ok=False,
                status="still_open",
                message=(
                    "demo_still_open_after_close"
                    if still_open_after
                    else "demo_state_unknown_after_close"
                ),
                ack=ack,
                fill_price=fill_price,
                deal_id=deal_id,
                still_open_after=still_open_after,
                confirm_status=confirm_status,
            )
        return self._close_result(
            account="demo",
            ok=True,
            status="ok",
            message="ok",
            ack=ack,
            fill_price=fill_price,
            deal_id=deal_id,
            still_open_after=still_open_after,
            closed_at_utc=datetime.utcnow().replace(tzinfo=timezone.utc).isoformat(),
            confirm_status=confirm_status,
        )

    def _close_live_mirror_position(
        self, rec: Dict[str, Any], close_direction: str, debug: bool
    ) -> Dict[str, Any]:
        """
        Best-effort close on LIVE account.
        Uses stored dealId when valid, otherwise resolves by epic+direction.
        """
        if bool((rec or {}).get("live_closed_at_utc")) and not bool(
            (rec or {}).get("live_close_pending")
        ):
            return self._close_result(
                account="live",
                ok=True,
                status="already_recorded_closed",
                message="live_already_recorded_closed",
                required=bool(self._get_live_account_meta(rec)),
                closed_at_utc=str((rec or {}).get("live_closed_at_utc") or ""),
            )
        live_meta = self._get_live_account_meta(rec)
        if not isinstance(live_meta, dict):
            return self._close_result(
                account="live",
                ok=True,
                status="not_required",
                message="live_not_required",
                required=False,
            )

        resolved_ok, deal_id, resolved_size, resolved_msg, hdrs = (
            self._resolve_live_close_target(
                rec=rec,
                close_direction=close_direction,
                debug=debug,
            )
        )
        if not resolved_ok:
            if resolved_msg == "live_already_closed":
                return self._close_result(
                    account="live",
                    ok=True,
                    status="already_closed",
                    message="live_already_closed",
                    deal_id=deal_id,
                    closed_at_utc=datetime.utcnow()
                    .replace(tzinfo=timezone.utc)
                    .isoformat(),
                )
            return self._close_result(
                account="live",
                ok=False,
                status="error",
                message=str(resolved_msg or "live_close_target_unresolved"),
                deal_id=deal_id,
            )
        if not (isinstance(deal_id, str) and deal_id):
            return self._close_result(
                account="live", ok=False, status="error", message="missing_live_deal_id"
            )

        epic = rec.get("epic") or (rec.get("instrument") or {}).get("epic")
        open_direction = (rec.get("direction") or "").strip().upper()
        if open_direction not in {"BUY", "SELL"}:
            open_direction = (
                "BUY" if str(close_direction).strip().upper() == "SELL" else "SELL"
            )
        try:
            qty = float(
                resolved_size or live_meta.get("size") or rec.get("size") or 0.0
            )
        except Exception:
            qty = 0.0
        if qty <= 0:
            return self._close_result(
                account="live",
                ok=False,
                status="error",
                message="invalid_live_size",
                deal_id=deal_id,
            )

        order = {
            "epic": epic,
            "direction": close_direction,
            "size": round(float(qty), 6),
            "orderType": "MARKET",
            "forceOpen": False,
            "guaranteedStop": False,
            "expiry": "-",
            "dealId": deal_id,
        }
        ok_close, ack, err_close, hdrs = submit_close_order(
            LIVE_CAPITAL_BASE,
            order,
            deal_id=deal_id,
            allow_post_fallback_on_delete_failure=False,
            debug=debug,
            headers=hdrs,
        )
        if not ok_close:
            return self._close_result(
                account="live",
                ok=False,
                status="submit_failed",
                message=str(err_close or "live_close_failed"),
                ack=ack if isinstance(ack, dict) else None,
                deal_id=deal_id,
            )
        fill_price, confirm_status = self._extract_fill_price_from_ack(
            base_url=LIVE_CAPITAL_BASE,
            headers=hdrs,
            ack=ack,
        )
        if confirm_status in {"REJECTED", "FAILED", "ERROR"}:
            return self._close_result(
                account="live",
                ok=False,
                status="confirm_rejected",
                message=f"live_close_{str(confirm_status).lower()}",
                ack=ack,
                fill_price=fill_price,
                deal_id=deal_id,
                confirm_status=confirm_status,
            )

        still_open_after = self._position_still_open(
            base_url=LIVE_CAPITAL_BASE,
            headers=hdrs,
            epic=epic,
            open_direction=open_direction,
            deal_id=deal_id,
        )
        if still_open_after is None or still_open_after:
            return self._close_result(
                account="live",
                ok=False,
                status="still_open",
                message=(
                    "live_still_open_after_close"
                    if still_open_after
                    else "live_state_unknown_after_close"
                ),
                ack=ack,
                fill_price=fill_price,
                deal_id=deal_id,
                still_open_after=still_open_after,
                confirm_status=confirm_status,
            )
        return self._close_result(
            account="live",
            ok=True,
            status="ok",
            message="ok",
            ack=ack,
            fill_price=fill_price,
            deal_id=deal_id,
            still_open_after=still_open_after,
            closed_at_utc=datetime.utcnow().replace(tzinfo=timezone.utc).isoformat(),
            confirm_status=confirm_status,
        )

    def _close_demo_and_live_parallel(
        self,
        rec: Dict[str, Any],
        close_direction: str,
        headers: Dict[str, str],
        debug: bool,
    ) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            future_map = {
                executor.submit(
                    self._close_demo_position,
                    rec,
                    close_direction,
                    dict(headers or {}),
                    debug,
                ): "demo",
                executor.submit(
                    self._close_live_mirror_position, rec, close_direction, debug
                ): "live",
            }
            for future, label in list(future_map.items()):
                try:
                    results[label] = future.result()
                except Exception as e:
                    results[label] = self._close_result(
                        account=label,
                        ok=False,
                        status="exception",
                        message=f"{label}_close_exception:{e}",
                    )
        return results

    def _build_pending_parallel_close_record(
        self,
        *,
        rec: Dict[str, Any],
        reason: str,
        demo_result: Dict[str, Any],
        live_result: Dict[str, Any],
    ) -> Dict[str, Any]:
        rec2 = dict(rec)
        now_iso = datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()
        demo_done = bool((demo_result or {}).get("ok"))
        live_done = bool((live_result or {}).get("ok"))

        rec2["close_pending"] = not (demo_done and live_done)
        rec2["pending_close_reason"] = reason
        rec2["last_close_stage"] = "parallel"
        rec2["last_close_attempt_utc"] = now_iso

        rec2["demo_close_pending"] = not demo_done
        rec2["live_close_pending"] = not live_done
        rec2["demo_close_status"] = demo_result.get("status")
        rec2["live_close_status"] = live_result.get("status")
        rec2["demo_close_reason"] = demo_result.get("message")
        rec2["live_close_reason"] = live_result.get("message")
        rec2["demo_close_ack"] = demo_result.get("ack")
        rec2["live_close_ack"] = live_result.get("ack")
        if isinstance(demo_result.get("fill_price"), (int, float)):
            rec2["demo_close_fill_price"] = float(demo_result.get("fill_price"))
        if isinstance(live_result.get("fill_price"), (int, float)):
            rec2["live_close_fill_price"] = float(live_result.get("fill_price"))
        if demo_done:
            rec2["demo_closed_at_utc"] = (
                rec.get("demo_closed_at_utc")
                or demo_result.get("closed_at_utc")
                or now_iso
            )
        if live_done and bool((live_result or {}).get("required")):
            rec2["live_closed_at_utc"] = (
                rec.get("live_closed_at_utc")
                or live_result.get("closed_at_utc")
                or now_iso
            )

        errors = []
        if not demo_done:
            errors.append(
                str(
                    demo_result.get("message")
                    or demo_result.get("status")
                    or "demo_close_failed"
                )
            )
        if not live_done:
            errors.append(
                str(
                    live_result.get("message")
                    or live_result.get("status")
                    or "live_close_failed"
                )
            )
        rec2["last_close_error"] = "; ".join(errors) if errors else None
        rec2["last_live_close_error"] = (
            str(live_result.get("message") or "") if not live_done else None
        )
        return rec2

    def _build_parallel_close_final_record(
        self,
        *,
        rec: Dict[str, Any],
        reason: str,
        demo_result: Dict[str, Any],
        live_result: Dict[str, Any],
        entry_price: Optional[float],
        qty: float,
        side: str,
        last_close: Optional[float],
        strategy_stop_val: Optional[float],
        stop: Optional[float],
        account_ccy: str,
        headers: Dict[str, str],
        debug: bool,
        meta_ccy_cache: Dict[str, Tuple[Optional[str], float]],
    ) -> Dict[str, Any]:
        del debug
        epic = rec.get("epic")
        direction = (rec.get("direction") or "").strip().upper()
        close_price_est = None
        for candidate in (live_result.get("fill_price"), demo_result.get("fill_price")):
            if isinstance(candidate, (int, float)):
                close_price_est = float(candidate)
                break
        if close_price_est is None:
            for candidate in (strategy_stop_val, stop, last_close):
                if isinstance(candidate, (int, float)):
                    close_price_est = float(candidate)
                    break

        pnl_est = None
        pnl_est_eur = None
        try:
            ep_val = float(entry_price) if entry_price is not None else None
            if ep_val is not None and close_price_est is not None:
                per_unit = (
                    (float(close_price_est) - ep_val)
                    if side == "long"
                    else (ep_val - float(close_price_est))
                )
                pnl_est = per_unit * float(qty)
                try:
                    ep_up = str(epic or "").upper()
                    inst_ccy, mult = meta_ccy_cache.get(ep_up, (None, 1.0))
                    if inst_ccy is None:
                        mkt_meta = _get_market_meta(ep_up, headers, debug=False) or {}
                        inst_ccy, mult = _extract_inst_ccy_and_multiplier(mkt_meta)
                        meta_ccy_cache[ep_up] = (inst_ccy, mult)
                    fx = (
                        _fx_rate(inst_ccy, account_ccy, headers, debug=False)
                        if inst_ccy
                        else 1.0
                    )
                    if isinstance(pnl_est, (int, float)):
                        pnl_est_eur = (
                            float(pnl_est)
                            * float(
                                mult
                                if (isinstance(mult, (int, float)) and mult > 0)
                                else 1.0
                            )
                            * float(fx)
                        )
                except Exception:
                    pnl_est_eur = None
        except Exception:
            pnl_est = None
            pnl_est_eur = None

        risk_pct_close = rec.get("risk_pct")
        try:
            if reason in ("stopped", "strategy_stop"):
                rp = _stopped_risk_pct(
                    entry_price, close_price_est, qty, rec.get("equity_at_entry")
                )
                if rp is not None:
                    risk_pct_close = float(rp)
        except Exception:
            pass

        closed_at = None
        for stamp in (
            live_result.get("closed_at_utc"),
            demo_result.get("closed_at_utc"),
        ):
            if isinstance(stamp, str) and stamp:
                closed_at = stamp
                break
        if not closed_at:
            closed_at = datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()

        return {
            "id": rec.get("id"),
            "epic": epic,
            "strategy": rec.get("strategy"),
            "instrument": rec.get("instrument"),
            "direction": direction,
            "side": rec.get("side"),
            "entry_time_utc": (
                rec.get("entry_time_utc")
                or rec.get("executed_at_utc")
                or rec.get("entry_candle_ts_utc")
            ),
            "closed_at_utc": closed_at,
            "reason": reason,
            "risk_pct": risk_pct_close,
            "risk_pct_initial": rec.get("risk_pct_initial"),
            "equity_at_entry": rec.get("equity_at_entry"),
            "strategy_stop": rec.get("strategy_stop"),
            "broker_stop": rec.get("broker_stop"),
            "strategy_stop_reference": rec.get("strategy_stop"),
            "broker_stop_reference": rec.get("broker_stop"),
            "initial_stop": rec.get("initial_stop"),
            "ack": live_result.get("ack") or demo_result.get("ack"),
            "demo_close_ack": demo_result.get("ack"),
            "live_close_ack": live_result.get("ack"),
            "demo_close_status": demo_result.get("status"),
            "live_close_status": live_result.get("status"),
            "demo_close_reason": demo_result.get("message"),
            "live_close_reason": live_result.get("message"),
            "demo_closed_at_utc": rec.get("demo_closed_at_utc")
            or demo_result.get("closed_at_utc"),
            "live_closed_at_utc": rec.get("live_closed_at_utc")
            or live_result.get("closed_at_utc"),
            "demo_close_fill_price": demo_result.get("fill_price"),
            "live_close_fill_price": live_result.get("fill_price"),
            "entry_price_est": entry_price,
            "close_price_est": close_price_est,
            "qty": float(qty),
            "pnl_estimate": pnl_est,
            "pnl_estimate_eur": pnl_est_eur,
            "pnl_ccy": account_ccy,
            "broker_accounts": rec.get("broker_accounts"),
            "live_deal_id": rec.get("live_deal_id"),
            "demo_deal_id": rec.get("demo_deal_id"),
            "notified": False,
        }

    def _notify_live_mirror_stop_failure(
        self, epic: str, new_stop: float, reason: str
    ) -> None:
        try:
            owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
                settings, "DEFAULT_FROM_EMAIL", None
            )
            if not owner:
                return
            from django.core.mail import send_mail

            txt = (
                f"Live mirror stop update failed for {epic}.\n"
                f"Requested stop: {new_stop}\n"
                f"Reason: {reason}\n"
            )
            send_mail(
                "Live mirror stop update failure alert",
                txt,
                None,
                [owner],
                fail_silently=True,
            )
        except Exception:
            pass

    def _mirror_live_stop_update(
        self, rec: Dict[str, Any], new_stop: float, debug: bool
    ) -> bool:
        """
        Best-effort mirror trailing-stop update to LIVE account for dual-write trades.
        """
        live_meta = self._get_live_account_meta(rec)
        if not isinstance(live_meta, dict):
            return True
        deal_id = live_meta.get("deal_id")
        if not (isinstance(deal_id, str) and deal_id):
            self._notify_live_mirror_stop_failure(
                str((rec or {}).get("epic") or ""),
                float(new_stop),
                "missing_live_deal_id",
            )
            return False
        live_gslo = None
        try:
            if isinstance(live_meta, dict):
                lg = live_meta.get("guaranteed_stop")
                if isinstance(lg, bool):
                    live_gslo = lg
                elif lg is not None:
                    live_gslo = str(lg).strip().lower() in {"1", "true", "yes", "on"}
        except Exception:
            live_gslo = None
        if live_gslo is None:
            live_gslo = bool((rec or {}).get("guaranteed_stop") is True)
        ok_stop, err_stop, _ = submit_stop_update(
            LIVE_CAPITAL_BASE,
            str(deal_id),
            float(new_stop),
            guaranteed_stop=bool(live_gslo),
            debug=debug,
        )
        if ok_stop:
            return True
        self._notify_live_mirror_stop_failure(
            str((rec or {}).get("epic") or ""),
            float(new_stop),
            str(err_stop or "live_stop_update_failed"),
        )
        return False

    # --- broker-side trailing stop update --------------------------------------
    def _update_trailing_stop(
        self, rec: Dict[str, Any], new_stop: float, headers: Dict[str, str], debug: bool
    ) -> bool:
        """
        Best-effort update of the stop level for an open position on Capital.com.

        Strategy:
          1) Find dealId by scanning GET /api/v1/positions for matching epic+direction.
          2) PUT /api/v1/positions/otc with {'dealId': ..., 'stopLevel': new_stop}.
        Returns True on 2xx success; False otherwise.
        """
        import requests
        from math import isfinite

        try:
            ep = (rec or {}).get("epic")
            direction = (rec or {}).get("direction")
            if not direction:
                side_val = (rec or {}).get("side")
                if isinstance(side_val, str):
                    side_val = side_val.strip().lower()
                    if side_val == "long":
                        direction = "BUY"
                    elif side_val == "short":
                        direction = "SELL"
            direction = str(direction).strip().upper() if direction else ""
            if not ep or not direction:
                return False
            # Build headers with API key if missing
            hdrs = dict(headers or {})
            try:
                from decouple import config as _dc

                api_key = _dc("CAPITAL_API_KEY", default=None)
                if api_key:
                    hdrs["X-CAP-API-KEY"] = api_key
            except Exception:
                pass
            hdrs.setdefault("Accept", "application/json")
            hdrs.setdefault("Content-Type", "application/json")

            # 1) Discover dealId: prefer stored rec['id'] when it looks like a real deal id
            deal_id = None
            try:
                rid = (rec or {}).get("id")
                if isinstance(rid, str) and rid and not rid.startswith("local-"):
                    deal_id = rid
            except Exception:
                deal_id = None
            try:
                if not deal_id:
                    r = requests.get(
                        f"{CAPITAL_BASE}/api/v1/positions",
                        headers=hdrs,
                        allow_redirects=False,
                        timeout=20,
                    )
                    if r.ok:
                        payload = None
                        try:
                            payload = r.json()
                        except Exception:
                            payload = None
                        items = []
                        if isinstance(payload, dict):
                            items = (
                                payload.get("positions") or payload.get("list") or []
                            )
                        elif isinstance(payload, list):
                            items = payload
                        # Flexible extraction
                        for it in items:
                            mkt = (it or {}).get("market") or {}
                            pos = (it or {}).get("position") or it or {}
                            ep2 = mkt.get("epic") or pos.get("epic") or it.get("epic")
                            dir2 = (
                                pos.get("direction") or it.get("direction") or ""
                            ).upper()
                            if (
                                str(ep2 or "").upper() == str(ep).upper()
                                and dir2 == str(direction).upper()
                            ):
                                deal_id = pos.get("dealId") or it.get("dealId")
                                if deal_id:
                                    break
            except Exception:
                deal_id = None
            if not deal_id:
                if debug:
                    try:
                        self.stderr.write(
                            f"Could not resolve dealId for {ep} {direction}; skip stop update"
                        )
                    except Exception:
                        pass
                return False

            # 2) Include account header if available
            try:
                acct = requests.get(
                    f"{CAPITAL_BASE}/api/v1/accounts",
                    headers=hdrs,
                    allow_redirects=False,
                    timeout=20,
                )
                if acct.ok:
                    data = acct.json() or {}
                    accs = data.get("accounts") if isinstance(data, dict) else None
                    if isinstance(accs, list) and accs:
                        aid = (accs[0] or {}).get("accountId")
                        if isinstance(aid, str) and aid:
                            hdrs["X-CAP-ACCOUNT-ID"] = aid
            except Exception:
                pass

            # 3) PUT the new stop using documented endpoint /api/v1/positions/{dealId}
            url1 = broker_url(CAPITAL_BASE, "positions", deal_id)
            body1 = {
                "stopLevel": float(new_stop),
                "guaranteedStop": bool((rec or {}).get("guaranteed_stop") is True),
            }
            if debug:
                try:
                    self.stdout.write(self.style.WARNING(f"PUT {url1} → {body1}"))
                except Exception:
                    pass
            resp = requests.put(
                url1, headers=hdrs, json=body1, allow_redirects=False, timeout=30
            )
            if 200 <= resp.status_code < 300:
                try:
                    self._mirror_live_stop_update(rec, float(new_stop), debug)
                except Exception:
                    pass
                return True

            # 4) Fallback: older-style endpoint via /positions/otc with dealId in body
            url2 = f"{CAPITAL_BASE}/api/v1/positions/otc"
            body2 = {
                "dealId": deal_id,
                "stopLevel": float(new_stop),
                "guaranteedStop": bool((rec or {}).get("guaranteed_stop") is True),
            }
            if debug:
                try:
                    self.stdout.write(self.style.WARNING(f"PUT {url2} → {body2}"))
                except Exception:
                    pass
            resp2 = requests.put(
                url2, headers=hdrs, json=body2, allow_redirects=False, timeout=30
            )
            if 200 <= resp2.status_code < 300:
                try:
                    self._mirror_live_stop_update(rec, float(new_stop), debug)
                except Exception:
                    pass
                return True

            # Attempt one retry with clamped bounds when broker returns invalid min/max stop errors
            try:
                import re as _re

                def _parse_err(txt: str):
                    try:
                        m = _re.search(
                            r"error\.invalid\.stoploss\.(minvalue|maxvalue)\s*:\s*([0-9.]+)",
                            str(txt) or "",
                        )
                        if m:
                            return (m.group(1), float(m.group(2)))
                    except Exception:
                        return (None, None)
                    return (None, None)

                kind, val = (None, None)
                # prefer primary error then fallback error
                k1, v1 = _parse_err(getattr(resp, "text", ""))
                k2, v2 = _parse_err(getattr(resp2, "text", ""))
                kind = k1 or k2
                val = v1 if k1 else (v2 if k2 else None)
                if kind in {"minvalue", "maxvalue"} and isinstance(val, (int, float)):
                    adj = float(new_stop)
                    eps = 1e-6
                    if kind == "maxvalue":
                        adj = min(adj, float(val) - eps)
                    else:
                        adj = max(adj, float(val) + eps)
                    # Retry with clamped value on primary endpoint
                    body1b = dict(body1)
                    body1b["stopLevel"] = adj
                    resp_b = requests.put(
                        url1,
                        headers=hdrs,
                        json=body1b,
                        allow_redirects=False,
                        timeout=30,
                    )
                    if 200 <= resp_b.status_code < 300:
                        try:
                            self._mirror_live_stop_update(rec, float(adj), debug)
                        except Exception:
                            pass
                        return True
                    # Retry with clamped value on fallback endpoint
                    body2b = dict(body2)
                    body2b["stopLevel"] = adj
                    resp2_b = requests.put(
                        url2,
                        headers=hdrs,
                        json=body2b,
                        allow_redirects=False,
                        timeout=30,
                    )
                    if 200 <= resp2_b.status_code < 300:
                        try:
                            self._mirror_live_stop_update(rec, float(adj), debug)
                        except Exception:
                            pass
                        return True
            except Exception:
                pass

            try:
                ep = (rec or {}).get("epic")
                direction = (rec or {}).get("direction") or (
                    (
                        "BUY"
                        if (rec or {}).get("side") == "long"
                        else "SELL" if (rec or {}).get("side") == "short" else None
                    )
                )
                self.stderr.write(
                    f"Stop update failed for {ep} {direction}: HTTP {resp.status_code} {resp.text} | Fallback: {resp2.status_code} {resp2.text}"
                )
            except Exception:
                pass
            return False
        except Exception:
            return False

    def _notify_exit_subscribers(self, closed_records):
        # Send emails when an exit was executed for VSE.
        # Only notify for strategy-driven exits.
        try:
            from django.conf import settings
            from django.core.mail import send_mail
            from core.models import Subscription
        except Exception:
            return

        site_url = (
            getattr(settings, "SITE_URL", "https://example.com")
            or "https://example.com"
        ).rstrip("/")
        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        closed_path = os.path.join(str(base_dir), "data", "closed_trades.json")

        # Pick pending notifications from file to make sending durable across crashes/restarts.
        history = []
        if os.path.exists(closed_path):
            try:
                with open(closed_path, "r", encoding="utf-8") as cf:
                    history = json.load(cf) or []
                if not isinstance(history, list):
                    history = []
            except Exception:
                history = []

        # Only records explicitly marked notified=False are considered pending (older entries w/o the flag are ignored)
        # Stop-outs (including strategy_stop) are intentionally excluded from subscriber exit emails.
        items = [
            r
            for r in (history or [])
            if (r or {}).get("reason")
            in (
                "volume_exit",
                "max_hold_positive",
                "color_reversal",
                "trail_touch",
                "force_close",
            )
            and (r or {}).get("notified") is False
        ]
        owner_items = [
            r
            for r in (history or [])
            if (r or {}).get("reason") == "broker_closed"
            and (r or {}).get("notified") is False
        ]
        # Fallback to this batch if nothing pending in file (fresh run before rewrite)
        if not items and closed_records:
            items = [
                r
                for r in (closed_records or [])
                if (r or {}).get("reason")
                in (
                    "volume_exit",
                    "max_hold_positive",
                    "color_reversal",
                    "trail_touch",
                    "force_close",
                )
            ]
            # Also mirror their presence in history to allow marking notified below
            if items:
                try:
                    # Merge (avoid duplicates by simple id/epic timestamp key)
                    def _key(x):
                        return (x.get("id"), x.get("epic"), x.get("closed_at_utc"))

                    have = {_key(r) for r in history}
                    for r in items:
                        k = _key(r)
                        if k not in have:
                            history.append(r)
                except Exception:
                    pass

        if not items and not owner_items:
            return

        active = list(
            Subscription.objects.filter(is_active=True, confirmed_at__isnull=False)
        )
        if not active and items:
            # No active subscribers — notify owner so exits are still tracked in logs
            try:
                owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
                    settings, "DEFAULT_FROM_EMAIL", None
                )
                if owner:
                    try:
                        summary = ", ".join(
                            [
                                str(
                                    (
                                        it.get("epic")
                                        or (it.get("instrument") or {}).get("symbol")
                                        or "—"
                                    )
                                )
                                for it in items
                            ]
                        )
                    except Exception:
                        summary = str(len(items)) + " exits"
                    send_mail(
                        "Exit notify (no subscribers)",
                        f"Exits: {summary}",
                        None,
                        [owner],
                        fail_silently=True,
                    )
            except Exception:
                pass
            # Even if no subscribers, still continue to mark items as notified below
        elif not active:
            # No items for subscribers, but may have owner-only items
            pass

        def human_reason(code: str) -> str:
            return "exit"

        for rec in items:
            try:
                inst = rec.get("instrument") or {}
                nm = inst.get("name") or inst.get("symbol") or (rec.get("epic") or "—")
                sym = inst.get("symbol") or (rec.get("epic") or "—")
                side = rec.get("side") or "—"
                reason = rec.get("reason") or "exit"
                entry = rec.get("entry_price_est")
                close = rec.get("close_price_est")
                # Prefer account-currency PnL if present; fallback to raw estimate
                pnl_eur = rec.get("pnl_estimate_eur")
                if not isinstance(pnl_eur, (int, float)):
                    pnl_eur = rec.get("pnl_estimate")

                # TradingView link
                ep = rec.get("epic")
                tvsym = f"CAPITALCOM:{ep}" if ep else None
                tv_url = (
                    f"https://www.tradingview.com/chart/?symbol={tvsym}"
                    if tvsym
                    else f"https://www.tradingview.com/search/?query={nm}"
                )

                # Subject without reason
                r_h = "exit"
                subject = f"Exit: {nm} ({side})"
                text = (
                    f"Instrument: {nm} ({sym})\n"
                    f"Side: {side}\n"
                    f"Entry≈: {_fmt_px(entry)}\nClose≈: {_fmt_px(close)}\n"
                    f"PnL est.: {('€%.2f' % pnl_eur) if isinstance(pnl_eur, (int,float)) else '—'}\n\n"
                    f"Open: {site_url}\nChart: {tv_url}\n"
                )
                html = f"""
                <div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220">
                  <h2 style="margin:0 0 12px 0;">Exit</h2>
                  <p style=\"margin:0 0 8px 0;\"><strong>Instrument:</strong> {nm} ({sym})</p>
                  <p style=\"margin:0 0 8px 0;\"><strong>Side:</strong> {side}</p>
                  <p style=\"margin:0 0 8px 0;\"><strong>Entry≈:</strong> {_fmt_px(entry)} &nbsp; <strong>Close≈:</strong> {_fmt_px(close)}</p>
                  <p style=\"margin:12px 0;\">
                    <a href=\"{site_url}\" style=\"background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;\">Open Dashboard</a>
                    &nbsp; &nbsp;
                    <a href=\"{tv_url}\" style=\"color:#0b5cff;text-decoration:none;\">Open TradingView</a>
                  </p>
                </div>
                """

                # Log intent for diagnostics (appears in vse_monitor.log)
                try:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Notify exit → {ep or sym} reason={reason} subs={len(active)}"
                        )
                    )
                except Exception:
                    pass

                # Per-subscriber send to include their unsubscribe token
                for sub in active:
                    try:
                        unsub_link = build_unsubscribe_link(sub, site_url)
                        html2 = html.replace(
                            "</div>",
                            '<p style="margin-top:24px;color:#6c757d;font-size:12px;">To unsubscribe, click <a href="'
                            + unsub_link
                            + '">unsubscribe</a>.</p></div>',
                        )
                        msg = build_subscriber_message(
                            subject=subject,
                            text=text + f"\nTo unsubscribe: {unsub_link}\n",
                            html=html2,
                            subscription=sub,
                            site_url=site_url,
                        )
                        try:
                            msg.send(fail_silently=False)
                        except Exception:
                            continue
                    except Exception:
                        continue
            except Exception as e:
                # Never fail the whole run due to email content issues; log and continue
                try:
                    self.stderr.write(f"Exit email build failed: {e}")
                except Exception:
                    pass

        # Mark sent items as notified=True and persist
        try:
            if history:
                keyed = {
                    (r.get("id"), r.get("epic"), r.get("closed_at_utc")): r
                    for r in history
                }
                for it in items:
                    k = (it.get("id"), it.get("epic"), it.get("closed_at_utc"))
                    try:
                        if k in keyed:
                            keyed[k]["notified"] = True
                    except Exception:
                        pass
                # Owner-only notifications for reconciled broker_closed
                if owner_items:
                    try:
                        owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
                            settings, "DEFAULT_FROM_EMAIL", None
                        )
                    except Exception:
                        owner = None
                    if owner:
                        try:
                            lines = []
                            for it in owner_items:
                                nm = (it.get("instrument") or {}).get("name") or (
                                    it.get("epic") or "—"
                                )
                                sd = (it.get("side") or "—").upper()
                                ts = it.get("closed_at_utc") or ""
                                lines.append(f"{nm} ({sd}) @ {ts}")
                            body = (
                                "Reconciled broker-closed positions (no subscriber email sent):\n"
                                + "\n".join(lines)
                            )
                            send_mail(
                                "Broker reconciliation: closed positions",
                                body,
                                None,
                                [owner],
                                fail_silently=True,
                            )
                            try:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"Owner notified for broker-closed: {len(owner_items)}"
                                    )
                                )
                            except Exception:
                                pass
                        except Exception:
                            pass
                    # Mark owner_items as notified regardless to avoid retry spam
                    for it in owner_items:
                        k = (it.get("id"), it.get("epic"), it.get("closed_at_utc"))
                        try:
                            if k in keyed:
                                keyed[k]["notified"] = True
                        except Exception:
                            pass
                # Preserve original order, update in place
                new_hist = []
                for r in history:
                    k = (r.get("id"), r.get("epic"), r.get("closed_at_utc"))
                    new_hist.append(keyed.get(k, r))
                with open(closed_path, "w", encoding="utf-8") as cf:
                    json.dump(new_hist[-1000:], cf, indent=2)
        except Exception as e:
            try:
                self.stderr.write(f"Failed to mark exits as notified: {e}")
            except Exception:
                pass

    def _notify_trailing_reposition(self, rec: Dict[str, Any], new_stop: float) -> None:
        """
        Email active subscribers asking to adjust the stop level to the new trailing value.
        """
        try:
            from django.conf import settings
            from core.models import Subscription
        except Exception:
            return

        site_url = (
            getattr(settings, "SITE_URL", "https://example.com")
            or "https://example.com"
        ).rstrip("/")
        active = list(
            Subscription.objects.filter(is_active=True, confirmed_at__isnull=False)
        )
        if not active:
            return

        inst = rec.get("instrument") or {}
        nm = inst.get("name") or inst.get("symbol") or (rec.get("epic") or "—")
        sym = inst.get("symbol") or (rec.get("epic") or "—")
        strat = rec.get("strategy") or "Volume Second Entry"
        side = (rec.get("side") or "").upper() or "—"
        old_stop = rec.get("stop")
        init_stop = rec.get("initial_stop")
        ep = rec.get("epic")
        tvsym = f"CAPITALCOM:{ep}" if ep else None
        tv_url = (
            f"https://www.tradingview.com/chart/?symbol={tvsym}"
            if tvsym
            else f"https://www.tradingview.com/search/?query={nm}"
        )

        subject = f"Adjust Stop: {nm} ({side})"
        text = (
            f"Instrument: {nm} ({sym})\n"
            f"Side: {side}\n"
            f"Suggested trailing stop: {_fmt_px(new_stop)}\n"
            f"Current recorded stop: {_fmt_px(old_stop)}\n"
            + (f"Initial stop: {_fmt_px(init_stop)}\n" if init_stop is not None else "")
            + "\n"
            f"Open: {site_url}\nChart: {tv_url}\n"
        )
        # Precompute optional initial stop HTML to avoid backslashes inside an f-string expression
        init_stop_html = (
            f'<p style="margin:0 0 8px 0;"><strong>Initial stop:</strong> {_fmt_px(init_stop)}</p>'
            if init_stop is not None
            else ""
        )
        html = f"""
        <div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220">
          <h2 style="margin:0 0 12px 0;">Trailing Stop Adjustment</h2>
          <p style=\"margin:0 0 8px 0;\"><strong>Instrument:</strong> {nm} ({sym})</p>
          <p style=\"margin:0 0 8px 0;\"><strong>Side:</strong> {side}</p>
          <p style=\"margin:0 0 8px 0;\"><strong>Suggested trailing stop:</strong> {_fmt_px(new_stop)}</p>
          <p style=\"margin:0 0 8px 0;\"><strong>Current recorded stop:</strong> {_fmt_px(old_stop)}</p>
          {init_stop_html}
          <p style=\"margin:12px 0;\">
            <a href=\"{site_url}\" style=\"background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;\">Open Dashboard</a>
            &nbsp; &nbsp;
            <a href=\"{tv_url}\" style=\"color:#0b5cff;text-decoration:none;\">Open TradingView</a>
          </p>

        </div>
        """

        for sub in active:
            try:
                unsub_link = build_unsubscribe_link(sub, site_url)
                html2 = html.replace(
                    "</div>",
                    '<p style="margin-top:24px;color:#6c757d;font-size:12px;">To unsubscribe, click <a href="'
                    + unsub_link
                    + '">unsubscribe</a>.</p></div>',
                )
                msg = build_subscriber_message(
                    subject=subject,
                    text=text + f"\nTo unsubscribe: {unsub_link}\n",
                    html=html2,
                    subscription=sub,
                    site_url=site_url,
                )
                try:
                    msg.send(fail_silently=False)
                except Exception:
                    continue
            except Exception:
                continue
