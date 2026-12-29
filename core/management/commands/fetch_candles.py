import os
import random
import sys
import time
from typing import Dict, List, Iterable

import pandas as pd
import requests
from decouple import config as dconfig
from django.core.management.base import BaseCommand

from core.broker_url import broker_url
from core.input_validation import instrument_code
from core.capital_auth import get_token_headers_with_retry, CAPITAL_BASE
from core.management.commands.setup_of_the_day import (
    fetch_last_n_day_candles,
    _load_candles_cache,  # type: ignore
    _parse_prices_to_df,  # type: ignore
    _save_candles_cache,  # type: ignore
    _maybe_merge_partial_today,  # type: ignore
)

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
INTRADAY_REQUEST_RETRIES = 5
INTRADAY_BASE_DELAY_S = 0.8
INTRADAY_PAGE_DELAY_S = 0.15


def _parse_epics(values: Iterable[str]) -> List[str]:
    out: List[str] = []
    for v in values:
        if not v:
            continue
        # split by | or , or whitespace
        parts = []  # type: List[str]
        for p in str(v).replace(",", "|").split("|"):
            p = p.strip().upper()
            if p:
                parts.append(p)
        out.extend(parts)
    # de-dup keep order
    seen = set()
    uniq: List[str] = []
    for e in out:
        if e not in seen:
            uniq.append(e)
            seen.add(e)
    return uniq


def _fmt_ts(ts: pd.Timestamp) -> str:
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t.strftime("%Y-%m-%dT%H:%M:%S")


def _resolution_bar_delta(resolution: str) -> pd.Timedelta:
    r = str(resolution or "HOUR").strip().upper()
    if r == "MINUTE":
        return pd.Timedelta(minutes=1)
    if r == "MINUTE_5":
        return pd.Timedelta(minutes=5)
    if r == "MINUTE_15":
        return pd.Timedelta(minutes=15)
    if r == "MINUTE_30":
        return pd.Timedelta(minutes=30)
    if r == "HOUR_4":
        return pd.Timedelta(hours=4)
    return pd.Timedelta(hours=1)


def _sleep_after_retry(resp: requests.Response, attempt: int) -> None:
    retry_after = str(resp.headers.get("Retry-After", "") or "").strip()
    sleep_for = 0.0
    if retry_after:
        try:
            sleep_for = max(float(retry_after), 0.0)
        except Exception:
            sleep_for = 0.0
    if sleep_for <= 0.0:
        sleep_for = float(INTRADAY_BASE_DELAY_S) * (2 ** int(attempt)) + random.uniform(
            0.0, 0.25
        )
    time.sleep(sleep_for)


def _capital_get_prices(
    url: str,
    headers: Dict[str, str],
    params: Dict[str, str | int],
    *,
    debug: bool = False,
    retries: int = INTRADAY_REQUEST_RETRIES,
) -> tuple[int, dict]:
    last_resp: requests.Response | None = None
    for attempt in range(max(1, int(retries))):
        resp = requests.get(
            url, headers=headers, params=params, timeout=30, allow_redirects=False
        )
        if 300 <= resp.status_code < 400:
            raise requests.HTTPError("Unexpected candle price redirect", response=resp)
        last_resp = resp
        if debug:
            print(f"[DBG] → status={resp.status_code}, bytes={len(resp.content)}")
        if resp.status_code == 404:
            return 404, {}
        if resp.status_code in RETRYABLE_STATUS_CODES and attempt < int(retries) - 1:
            if debug:
                print(
                    f"[DBG] → retryable intraday status {resp.status_code} "
                    f"(attempt {attempt + 1}/{int(retries)}), backing off"
                )
            _sleep_after_retry(resp, attempt)
            continue
        resp.raise_for_status()
        return resp.status_code, (resp.json() or {})
    if last_resp is not None:
        last_resp.raise_for_status()
    raise RuntimeError("intraday request failed without response")


def _fetch_intraday_candles_recent(
    epic: str,
    headers: Dict[str, str],
    *,
    resolution: str = "HOUR",
    max_n: int = 96,
    debug: bool = False,
) -> pd.DataFrame:
    url = broker_url(CAPITAL_BASE, "prices", epic)
    params = {"resolution": resolution, "max": int(max_n)}
    if debug:
        print(f"[DBG] GET {url}?resolution={resolution}&max={max_n}")
    status, data = _capital_get_prices(url, headers, params, debug=debug)
    if status == 404:
        if debug:
            print(f"[DBG] → no recent intraday data for {epic}")
        return pd.DataFrame()
    prices = data.get("prices") or []
    if debug:
        print(f"[DBG] → intraday prices returned: {len(prices)}")
    return _parse_prices_to_df(prices)


def _fetch_intraday_history(
    epic: str,
    headers: Dict[str, str],
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
    *,
    resolution: str = "HOUR",
    max_per: int = 500,
    debug: bool = False,
) -> pd.DataFrame:
    url = broker_url(CAPITAL_BASE, "prices", epic)
    out: List[pd.DataFrame] = []
    bar_delta = _resolution_bar_delta(resolution)
    start_dt = pd.Timestamp(start_dt).tz_localize(None)
    end_dt = pd.Timestamp(end_dt).tz_localize(None)
    cur_end = pd.Timestamp(end_dt)
    seen_earliest = None
    max_iters = max(
        20, int((end_dt - start_dt) / bar_delta) // max(1, int(max_per)) + 8
    )
    for _ in range(max_iters):
        params = {"resolution": resolution, "max": int(max_per), "to": _fmt_ts(cur_end)}
        if debug:
            print(
                f"[DBG] GET {url}?resolution={resolution}&max={max_per}&to={params['to']}"
            )
        status, data = _capital_get_prices(url, headers, params, debug=debug)
        if status == 404:
            if debug:
                print(
                    f"[DBG] → no intraday data for {epic} up to {params['to']}, stopping"
                )
            break
        prices = data.get("prices") or []
        df = _parse_prices_to_df(prices)
        if df is None or df.empty:
            break
        out.append(df)
        earliest = pd.Timestamp(df.index[0]).tz_localize(None)
        if seen_earliest is not None and earliest >= seen_earliest:
            break
        seen_earliest = earliest
        if earliest <= start_dt:
            break
        if INTRADAY_PAGE_DELAY_S > 0:
            time.sleep(INTRADAY_PAGE_DELAY_S)
        cur_end = earliest - bar_delta
    if not out:
        return pd.DataFrame()
    merged = pd.concat(out).sort_index()
    merged = merged[~merged.index.duplicated(keep="last")]
    idx = pd.to_datetime(merged.index, utc=True, errors="coerce")
    if isinstance(idx, pd.DatetimeIndex):
        try:
            idx = idx.tz_convert(None)
        except Exception:
            pass
    merged.index = idx
    return merged.copy()


class Command(BaseCommand):
    help = (
        "Fetch recent daily candles for one or more EPICs and update the local cache (data/candles).\n"
        "Example: manage.py fetch_candles --epic 'BTCUSD|UNIUSD|USCOCOA|J225|DXY' --max 120 --merge-today\n"
        "Optional: add --hourly to also cache hourly candles (data/candles/<EPIC>_HOUR.csv).\n"
        "Optional: add --hourly-250-days to backfill ~250 days of hourly candles.\n"
        "Optional: add --hourly-days N to backfill the last N days of hourly candles."
    )
    requires_system_checks = []

    def add_arguments(self, parser):
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument(
            "--epic-stdin",
            action="store_true",
            help="Read one instrument code from standard input.",
        )
        source.add_argument(
            "--epic",
            action="append",
            help="EPIC(s) separated by '|' or ','; may be specified multiple times.",
        )
        parser.add_argument(
            "--max",
            type=int,
            default=450,
            help="Max daily candles to fetch per EPIC (default: 450)",
        )
        parser.add_argument(
            "--latest",
            action="store_true",
            help="Fetch only the latest bar (equivalent to --max 1).",
        )
        parser.add_argument(
            "--merge-today",
            action="store_true",
            help=(
                "If the last daily bar is before today (Europe/Berlin), fetch intraday bars and "
                "append a synthesized partial daily bar for today."
            ),
        )
        parser.add_argument(
            "--hourly",
            action="store_true",
            help="Also fetch hourly candles and update the hourly cache.",
        )
        parser.add_argument(
            "--hourly-250-days",
            action="store_true",
            help="Fetch the last 250 days of hourly candles (paged) and update the hourly cache.",
        )
        parser.add_argument(
            "--hourly-days",
            type=int,
            default=None,
            help="Fetch the last N days of hourly candles (paged) and update the hourly cache.",
        )
        parser.add_argument(
            "--hourly-max",
            type=int,
            default=500,
            help="Max hourly candles to fetch per EPIC when --hourly is set (default: 500).",
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        if opts.get("epic_stdin"):
            epics = [instrument_code(sys.stdin.read(129)).upper()]
        else:
            epics = _parse_epics(opts.get("epic", []) or [])
        if not epics:
            self.stderr.write("No EPICs provided.")
            return

        # Determine how many bars to fetch: --latest wins over --max
        latest_only = bool(opts.get("latest"))
        max_n = 1 if latest_only else int(opts.get("max") or 450)
        merge_today = bool(opts.get("merge_today"))
        hourly = bool(opts.get("hourly"))
        hourly_250_days = bool(opts.get("hourly_250_days"))
        hourly_days = opts.get("hourly_days")
        try:
            hourly_days = int(hourly_days) if hourly_days is not None else None
        except Exception:
            hourly_days = None
        if hourly_days is not None and hourly_days <= 0:
            hourly_days = None
        hourly_max = 1 if latest_only else int(opts.get("hourly_max") or 500)
        debug = bool(opts.get("debug"))
        if hourly_250_days or hourly_days is not None:
            hourly = True

        # Login and prepare headers
        try:
            headers: Dict[str, str] = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception as e:
            self.stderr.write(f"Login failed: {e}")
            return
        api_key = dconfig("CAPITAL_API_KEY", default=None)
        if api_key:
            headers = dict(headers)
            headers["X-CAP-API-KEY"] = api_key

        # Ensure cache folder exists
        try:
            base_dir = os.getcwd()
            os.makedirs(os.path.join(base_dir, "data", "candles"), exist_ok=True)
        except Exception:
            pass

        # Iterate EPICs
        for epic in epics:
            try:
                old = None
                try:
                    old = _load_candles_cache(epic, "DAY")  # type: ignore
                except Exception:
                    old = None
                old_rows = 0 if old is None or old.empty else int(len(old))

                df = fetch_last_n_day_candles(
                    epic=epic, token_headers=headers, max_n=max_n, debug=debug
                )
                if merge_today:
                    try:
                        df = _maybe_merge_partial_today(
                            df,
                            epic,
                            headers,
                            tz_name="Europe/Berlin",
                            intraday_resolution="HOUR",
                            debug=debug,
                        )
                        # re-save merged candles into cache (best effort)
                        _save_candles_cache(epic, df, resolution="DAY", debug=debug)  # type: ignore
                    except Exception:
                        if debug:
                            self.stderr.write(f"[DBG] merge-today failed for {epic}")

                # Report delta rows from cache
                new = None
                try:
                    new = _load_candles_cache(epic, "DAY")  # type: ignore
                except Exception:
                    new = None
                new_rows = 0 if new is None or new.empty else int(len(new))
                delta = new_rows - old_rows
                if df is not None and not df.empty:
                    try:
                        first = df.index[0].isoformat()
                        last = df.index[-1].isoformat()
                        self.stdout.write(
                            f"{epic}: fetched={len(df)} cacheΔ={delta} first={first} last={last}"
                        )
                    except Exception:
                        self.stdout.write(f"{epic}: fetched={len(df)} cacheΔ={delta}")
                else:
                    self.stdout.write(f"{epic}: fetched=0 cacheΔ={delta}")

                if hourly:
                    old_h = None
                    try:
                        old_h = _load_candles_cache(epic, "HOUR")  # type: ignore
                    except Exception:
                        old_h = None
                    old_h_rows = 0 if old_h is None or old_h.empty else int(len(old_h))
                    if hourly_days is not None or hourly_250_days:
                        end_dt = pd.Timestamp.utcnow().floor("h").tz_localize(None)
                        backfill_days = (
                            int(hourly_days) if hourly_days is not None else 250
                        )
                        start_dt = end_dt - pd.Timedelta(days=backfill_days)
                        df_h = _fetch_intraday_history(
                            epic=epic,
                            headers=headers,
                            start_dt=start_dt,
                            end_dt=end_dt,
                            resolution="HOUR",
                            max_per=500,
                            debug=debug,
                        )
                    else:
                        df_h = _fetch_intraday_candles_recent(
                            epic=epic,
                            headers=headers,
                            resolution="HOUR",
                            max_n=hourly_max,
                            debug=debug,
                        )
                    if df_h is not None and not df_h.empty:
                        _save_candles_cache(epic, df_h, resolution="HOUR", debug=debug)  # type: ignore
                    new_h = None
                    try:
                        new_h = _load_candles_cache(epic, "HOUR")  # type: ignore
                    except Exception:
                        new_h = None
                    new_h_rows = 0 if new_h is None or new_h.empty else int(len(new_h))
                    delta_h = new_h_rows - old_h_rows
                    if df_h is not None and not df_h.empty:
                        try:
                            first_h = df_h.index[0].isoformat()
                            last_h = df_h.index[-1].isoformat()
                            self.stdout.write(
                                f"{epic}: hourly fetched={len(df_h)} cacheΔ={delta_h} first={first_h} last={last_h}"
                            )
                        except Exception:
                            self.stdout.write(
                                f"{epic}: hourly fetched={len(df_h)} cacheΔ={delta_h}"
                            )
                    else:
                        self.stdout.write(f"{epic}: hourly fetched=0 cacheΔ={delta_h}")
            except Exception as e:
                self.stderr.write(f"{epic}: fetch failed: {e}")
