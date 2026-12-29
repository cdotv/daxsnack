#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.input_validation import data_file
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd

from tools.vse_monte_carlo import (  # noqa: E402
    monte_carlo_daily_return_summary,
    resampled_return_paths,
)

DEFAULT_HISTORY = "data/account_history.json"
DEFAULT_LOG = "data/account_snapshot.log"
DEFAULT_SNAPSHOT = "data/account_snapshot.json"
DEFAULT_JSON = "data/live_account_monte_carlo_full.json"
DEFAULT_SVG = "data/live_account_monte_carlo_full.svg"

_START_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4}) START account_snapshot$"
)
_EQ_RE = re.compile(r"equity=(?P<equity>[0-9]+(?:\.[0-9]+)?)\)")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Render a Monte Carlo SVG from live account equity history."
    )
    ap.add_argument("--history", default=DEFAULT_HISTORY)
    ap.add_argument("--log", default=DEFAULT_LOG)
    ap.add_argument("--snapshot", default=DEFAULT_SNAPSHOT)
    ap.add_argument(
        "--since", default="", help="Optional ISO date anchor, e.g. 2025-09-01"
    )
    ap.add_argument("--paths", type=int, default=80, help="Number of visible MC paths.")
    ap.add_argument(
        "--mc-summary-paths",
        type=int,
        default=800,
        help="Number of MC paths used for summary stats.",
    )
    ap.add_argument("--block-len", type=int, default=10)
    ap.add_argument("--seed", type=int, default=29)
    ap.add_argument("--json-out", default=DEFAULT_JSON)
    ap.add_argument("--svg-out", default=DEFAULT_SVG)
    return ap.parse_args()


def _read_json(path: str) -> Any:
    path = data_file(path)
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _load_live_equity_from_log(
    log_path: str, snapshot_path: str, *, since: str = ""
) -> pd.Series:
    rows: dict[int, float] = {}
    pending_ts: str | None = None
    log_path = data_file(log_path, ".log", ".txt")
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            line = raw.rstrip("\n")
            m = _START_RE.match(line)
            if m:
                pending_ts = str(m.group("ts"))
                continue
            m = _EQ_RE.search(line)
            if pending_ts and m:
                try:
                    dt = datetime.strptime(pending_ts, "%Y-%m-%dT%H:%M:%S%z")
                    ts = int(dt.timestamp())
                    eq = float(m.group("equity"))
                except Exception:
                    pending_ts = None
                    continue
                if ts > 0 and math.isfinite(eq) and eq > 0.0:
                    rows[ts] = float(eq)
                pending_ts = None

    if snapshot_path and os.path.exists(data_file(snapshot_path)):
        snap = _read_json(snapshot_path)
        if isinstance(snap, dict):
            try:
                ts = int(snap.get("ts"))
                eq = float(snap.get("equity"))
            except Exception:
                ts = 0
                eq = float("nan")
            if ts > 0 and math.isfinite(eq) and eq > 0.0:
                rows[ts] = eq

    if not rows:
        raise SystemExit(f"No valid equity samples found in {log_path}")

    ts_sorted = sorted(rows)
    idx = pd.DatetimeIndex(
        [pd.Timestamp(ts, unit="s", tz="UTC") for ts in ts_sorted], name="ts"
    )
    series = pd.Series([float(rows[ts]) for ts in ts_sorted], index=idx, dtype=float)

    if since:
        anchor = pd.Timestamp(str(since), tz="UTC")
        series = series[series.index >= anchor]
        if series.empty:
            raise SystemExit(f"No live equity samples at or after {since}")

    return series


def _load_live_equity_series(
    history_path: str, snapshot_path: str, *, since: str = ""
) -> pd.Series:
    history = _read_json(history_path)
    if not isinstance(history, list):
        raise SystemExit(f"Expected list in {history_path}")

    rows: dict[int, float] = {}
    for item in history:
        if not isinstance(item, dict):
            continue
        try:
            ts = int(item.get("ts"))
            eq = float(item.get("equity"))
        except Exception:
            continue
        if not math.isfinite(eq) or eq <= 0.0:
            continue
        rows[ts] = eq

    if snapshot_path and os.path.exists(data_file(snapshot_path)):
        snap = _read_json(snapshot_path)
        if isinstance(snap, dict):
            try:
                ts = int(snap.get("ts"))
                eq = float(snap.get("equity"))
            except Exception:
                ts = 0
                eq = float("nan")
            if ts > 0 and math.isfinite(eq) and eq > 0.0:
                rows[ts] = eq

    if not rows:
        raise SystemExit("No valid equity samples found in history/snapshot files")

    ts_sorted = sorted(rows)
    idx = pd.DatetimeIndex(
        [pd.Timestamp(ts, unit="s", tz="UTC") for ts in ts_sorted], name="ts"
    )
    series = pd.Series([float(rows[ts]) for ts in ts_sorted], index=idx, dtype=float)

    if since:
        anchor = pd.Timestamp(str(since), tz="UTC")
        series = series[series.index >= anchor]
        if series.empty:
            raise SystemExit(f"No live equity samples at or after {since}")

    return series


def _daily_last_equity(series: pd.Series) -> pd.Series:
    if series.empty:
        return series
    daily = series.sort_index().groupby(series.index.normalize()).last()
    daily.index = pd.DatetimeIndex(daily.index, tz="UTC", name="date")
    return daily.astype(float)


def _returns_from_equity(series: pd.Series) -> pd.Series:
    if series.empty or len(series) < 2:
        return pd.Series(dtype=float)
    return series.pct_change().dropna().astype(float)


def _select_contiguous_window(
    series: pd.Series, *, max_gap_days: int = 7
) -> tuple[pd.Series, dict[str, Any]]:
    if series.empty or len(series) < 2:
        return series, {"used_gap_split": False}
    idx = pd.DatetimeIndex(series.index)
    gap_days = np.asarray(
        [
            max(
                0.0,
                (pd.Timestamp(idx[i]) - pd.Timestamp(idx[i - 1])).total_seconds()
                / 86400.0,
            )
            for i in range(1, len(idx))
        ],
        dtype=float,
    )
    if gap_days.size <= 0:
        return series, {"used_gap_split": False}
    max_pos = int(np.argmax(gap_days))
    max_gap = float(gap_days[max_pos])
    if max_gap <= float(max_gap_days):
        return series, {"used_gap_split": False, "max_gap_days": max_gap}
    split_at = max_pos + 1
    window = series.iloc[split_at:]
    return window, {
        "used_gap_split": True,
        "max_gap_days": max_gap,
        "split_after_ts": pd.Timestamp(idx[split_at - 1]).isoformat(),
        "window_start_ts": (
            pd.Timestamp(window.index[0]).isoformat() if len(window) else None
        ),
    }


def _metrics_from_returns(rets: pd.Series) -> dict[str, float]:
    rets = rets.dropna().astype(float)
    if rets.empty:
        return {
            "ann_return_pct": 0.0,
            "sharpe": 0.0,
            "max_dd_pct": 0.0,
            "total_return_pct": 0.0,
            "periods_per_year": 252.0,
        }

    try:
        rets = rets.sort_index()
    except Exception:
        pass

    mu = float(rets.mean())
    sd = float(rets.std(ddof=1)) if len(rets) > 1 else float(rets.std())
    growth = float((1.0 + rets).prod())

    years = 0.0
    if isinstance(rets.index, pd.DatetimeIndex) and len(rets.index) >= 2:
        seconds = (
            pd.Timestamp(rets.index[-1]) - pd.Timestamp(rets.index[0])
        ).total_seconds()
        years = float(seconds) / float(365.25 * 24.0 * 3600.0) if seconds > 0.0 else 0.0

    if years > 0.0:
        periods_per_year = float(len(rets)) / float(years)
        ann = growth ** (1.0 / years) - 1.0 if growth > 0.0 else -1.0
    else:
        periods_per_year = 252.0
        ann = (
            growth ** (252.0 / max(1.0, float(len(rets)))) - 1.0
            if growth > 0.0
            else -1.0
        )

    sharpe = 0.0
    if math.isfinite(sd) and sd > 1e-12:
        sharpe = math.sqrt(max(1.0, periods_per_year)) * (mu / sd)

    eq = np.cumprod(1.0 + rets.to_numpy(dtype=float))
    peak = np.maximum.accumulate(eq)
    dd = np.divide(eq, peak, out=np.ones_like(eq), where=peak > 0.0) - 1.0
    max_dd_pct = abs(float(np.min(dd))) * 100.0 if dd.size else 0.0

    return {
        "ann_return_pct": float(ann * 100.0),
        "sharpe": float(sharpe),
        "max_dd_pct": float(max_dd_pct),
        "total_return_pct": float((growth - 1.0) * 100.0),
        "periods_per_year": float(periods_per_year),
    }


def _equity_from_returns(returns: np.ndarray, *, start_equity: float) -> np.ndarray:
    if returns.size <= 0:
        return np.asarray([float(start_equity)], dtype=float)
    growth = np.cumprod(1.0 + returns.astype(float, copy=False))
    return np.concatenate(([float(start_equity)], float(start_equity) * growth))


def _line_path(x_vals: np.ndarray, y_vals: np.ndarray) -> str:
    pts = [f"M {x_vals[0]:.2f} {y_vals[0]:.2f}"]
    for x, y in zip(x_vals[1:], y_vals[1:]):
        pts.append(f"L {x:.2f} {y:.2f}")
    return " ".join(pts)


def _text(
    x: float,
    y: float,
    text: str,
    *,
    size: int = 14,
    fill: str = "#141414",
    weight: str = "400",
    anchor: str = "start",
    css_class: str = "",
) -> str:
    class_attr = f' class="{css_class}"' if css_class else ""
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" font-weight="{weight}"{class_attr} '
        f'text-anchor="{anchor}" font-family="IBM Plex Sans, Inter, Arial, sans-serif">{escape(text)}</text>'
    )


def render_svg(
    *,
    equity: pd.Series,
    sample_paths: np.ndarray,
    summary: dict[str, Any],
    meta: dict[str, Any],
    out_path: str,
) -> None:
    width = 1600
    height = 980
    plot_x = 90
    plot_y = 150
    plot_w = 1180
    plot_h = 680
    panel_x = 1305
    panel_y = 150
    panel_w = 235

    realized_eq = equity.to_numpy(dtype=float, copy=False)
    start_equity = float(realized_eq[0])
    sample_eq = np.asarray(
        [
            _equity_from_returns(path, start_equity=start_equity)
            for path in sample_paths
        ],
        dtype=float,
    )
    all_eq = (
        np.vstack([sample_eq, realized_eq.reshape(1, -1)])
        if sample_eq.size
        else realized_eq.reshape(1, -1)
    )

    y_min = float(np.min(all_eq)) * 0.98
    y_max = float(np.max(all_eq)) * 1.02
    x_span = max(1, realized_eq.size - 1)
    y_span = max(1.0, y_max - y_min)

    def px_x(i: int) -> float:
        return plot_x + (float(i) / float(x_span)) * plot_w

    def px_y(v: float) -> float:
        return plot_y + plot_h - ((float(v) - y_min) / y_span) * plot_h

    x_vals = np.asarray([px_x(i) for i in range(realized_eq.size)], dtype=float)

    svg: list[str] = []
    svg.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
    )
    svg.append("""<style>
.chart-bg { fill: #e9ecef; }
.chart-panel { fill: #ffffff; stroke: #dfe3e6; stroke-width: 1.5; }
.chart-grid { stroke: rgba(0,0,0,0.07); stroke-width: 1; }
.chart-grid-soft { stroke: rgba(0,0,0,0.03); stroke-width: 1; }
.chart-envelope { fill: rgba(43,43,43,0.08); stroke: none; }
.chart-path-a { stroke: rgba(80,110,170,0.18); fill: none; stroke-width: 1.2; }
.chart-path-b { stroke: rgba(210,110,110,0.15); fill: none; stroke-width: 1.2; }
.chart-median { stroke: rgba(76,79,82,0.9); fill: none; stroke-width: 2.4; stroke-dasharray: 8 6; }
.chart-realized { stroke: rgba(20,20,20,0.95); fill: none; stroke-width: 4; }
.chart-legend-box { fill: rgba(43,43,43,0.08); stroke: none; }
.chart-text { fill: #141414; }
.chart-muted { fill: #4c4f52; }
@media (prefers-color-scheme: light) {
  .chart-bg { fill: #e9ecef; }
  .chart-panel { fill: #ffffff; stroke: #dfe3e6; }
  .chart-grid { stroke: rgba(0,0,0,0.07); }
  .chart-grid-soft { stroke: rgba(0,0,0,0.03); }
  .chart-envelope { fill: rgba(43,43,43,0.08); }
  .chart-path-a { stroke: rgba(80,110,170,0.18); }
  .chart-path-b { stroke: rgba(210,110,110,0.15); }
  .chart-median { stroke: rgba(76,79,82,0.9); }
  .chart-realized { stroke: rgba(20,20,20,0.95); }
  .chart-legend-box { fill: rgba(43,43,43,0.08); }
  .chart-text { fill: #141414; }
  .chart-muted { fill: #4c4f52; }
}
@media (prefers-color-scheme: dark) {
  .chart-bg { fill: #0b0e11; }
  .chart-panel { fill: #0f1317; stroke: #0a0d10; }
  .chart-grid { stroke: rgba(255,255,255,0.065); }
  .chart-grid-soft { stroke: rgba(255,255,255,0.03); }
  .chart-envelope { fill: rgba(207,207,207,0.10); }
  .chart-path-a { stroke: rgba(120,150,220,0.18); }
  .chart-path-b { stroke: rgba(255,130,130,0.16); }
  .chart-median { stroke: rgba(154,163,166,0.95); }
  .chart-realized { stroke: rgba(232,232,232,0.98); }
  .chart-legend-box { fill: rgba(207,207,207,0.10); }
  .chart-text { fill: #e8e8e8; }
  .chart-muted { fill: #9aa3a6; }
}
</style>""")
    svg.append(f'<rect width="{width}" height="{height}" class="chart-bg" />')
    svg.append(
        f'<rect x="{plot_x}" y="{plot_y}" width="{plot_w}" height="{plot_h}" rx="24" class="chart-panel" />'
    )
    svg.append(
        f'<rect x="{panel_x}" y="{panel_y}" width="{panel_w}" height="{plot_h}" rx="24" class="chart-panel" />'
    )
    svg.append(
        _text(
            90,
            58,
            "Daxsnack Live Account Monte Carlo",
            size=30,
            weight="700",
            css_class="chart-text",
        )
    )
    svg.append(
        _text(
            90,
            94,
            "Observed live account equity window • bootstrapped alternate equity paths from live account snapshots",
            size=15,
            css_class="chart-muted",
        )
    )
    svg.append(
        _text(
            90,
            118,
            f"Visible paths {meta['visible_paths']} • MC summary paths {meta['summary_paths']} • block length {meta['block_len']}",
            size=13,
            css_class="chart-muted",
        )
    )

    first_dt = pd.Timestamp(equity.index[0])
    last_dt = pd.Timestamp(equity.index[-1])
    for i in range(6):
        frac = i / 5.0
        x = plot_x + frac * plot_w
        y = plot_y + plot_h - frac * plot_h
        svg.append(
            f'<line x1="{x:.1f}" y1="{plot_y:.1f}" x2="{x:.1f}" y2="{plot_y + plot_h:.1f}" class="chart-grid" />'
        )
        svg.append(
            f'<line x1="{plot_x:.1f}" y1="{y:.1f}" x2="{plot_x + plot_w:.1f}" y2="{y:.1f}" class="chart-grid" />'
        )
        ix = int(round(frac * x_span))
        dt = first_dt + (last_dt - first_dt) * frac
        eq_val = y_min + frac * y_span
        svg.append(
            _text(
                x,
                plot_y + plot_h + 26,
                dt.strftime("%Y-%m-%d"),
                size=12,
                anchor="middle",
                css_class="chart-muted",
            )
        )
        svg.append(
            _text(
                plot_x - 14,
                y + 4,
                f"{eq_val:,.0f}",
                size=12,
                anchor="end",
                css_class="chart-muted",
            )
        )
        _ = ix

    if sample_eq.size:
        p10 = np.percentile(sample_eq, 10.0, axis=0)
        p90 = np.percentile(sample_eq, 90.0, axis=0)
        pts = [f"{x_vals[i]:.2f},{px_y(p10[i]):.2f}" for i in range(len(p10))]
        pts += [
            f"{x_vals[i]:.2f},{px_y(p90[i]):.2f}" for i in range(len(p90) - 1, -1, -1)
        ]
        svg.append(f'<polygon points="{" ".join(pts)}" class="chart-envelope" />')

    for idx, eq_path in enumerate(sample_eq):
        klass = "chart-path-a" if idx % 2 == 0 else "chart-path-b"
        svg.append(
            f'<path d="{_line_path(x_vals, np.asarray([px_y(v) for v in eq_path], dtype=float))}" '
            f'class="{klass}" />'
        )

    if sample_eq.size:
        median_eq = np.median(sample_eq, axis=0)
        svg.append(
            f'<path d="{_line_path(x_vals, np.asarray([px_y(v) for v in median_eq], dtype=float))}" '
            f'class="chart-median" />'
        )

    svg.append(
        f'<path d="{_line_path(x_vals, np.asarray([px_y(v) for v in realized_eq], dtype=float))}" '
        f'class="chart-realized" />'
    )

    svg.append(
        _text(
            plot_x + plot_w / 2,
            plot_y + plot_h + 62,
            "Live account history date",
            size=15,
            weight="600",
            anchor="middle",
            css_class="chart-text",
        )
    )
    svg.append(
        f'<text x="30" y="{plot_y + plot_h / 2:.1f}" transform="rotate(-90 30 {plot_y + plot_h / 2:.1f})" font-size="15" fill="#141414" class="chart-text" font-weight="600" text-anchor="middle" font-family="IBM Plex Sans, Inter, Arial, sans-serif">Account equity (€)</text>'
    )

    svg.append(
        _text(
            panel_x + 20,
            panel_y + 34,
            "Live Summary",
            size=20,
            weight="700",
            css_class="chart-text",
        )
    )
    y = panel_y + 72
    lines = [
        ("Window start", str(meta["window_start"])),
        ("Window end", str(meta["window_end"])),
        ("History points", str(meta["points"])),
        ("Return periods", str(meta["periods"])),
        ("Start equity", f"{meta['start_equity']:,.2f}"),
        ("End equity", f"{meta['end_equity']:,.2f}"),
        ("Realized total", f"{meta['realized_total_return_pct']:.2f}%"),
        ("Realized ann.", f"{meta['realized_ann_return_pct']:.2f}%"),
        ("Realized Sharpe", f"{meta['realized_sharpe']:.3f}"),
        ("Realized max DD", f"{meta['realized_max_dd_pct']:.2f}%"),
        ("MC median total", f"{summary.get('mc_median_total_return_pct', 0.0):.2f}%"),
        ("MC P05 total", f"{summary.get('mc_p05_total_return_pct', 0.0):.2f}%"),
        ("MC P95 DD", f"{summary.get('mc_p95_max_dd_pct', 0.0):.2f}%"),
        ("P(DD > 10%)", f"{summary.get('mc_prob_dd_gt_10', 0.0):.3f}"),
        ("Since-anchor total", f"{meta['snapshot_total_delta_pct']:.2f}%"),
    ]
    for label, value in lines:
        svg.append(
            _text(
                panel_x + 20, y, label, size=12, weight="600", css_class="chart-muted"
            )
        )
        svg.append(
            _text(
                panel_x + panel_w - 20,
                y,
                value,
                size=13,
                weight="700",
                anchor="end",
                css_class="chart-text",
            )
        )
        y += 28

    y += 18
    svg.append(
        _text(panel_x + 20, y, "Legend", size=16, weight="700", css_class="chart-text")
    )
    y += 24
    svg.append(
        f'<line x1="{panel_x+20}" y1="{y:.1f}" x2="{panel_x+70}" y2="{y:.1f}" class="chart-realized" />'
    )
    svg.append(
        _text(
            panel_x + 80, y + 4, "realized live path", size=12, css_class="chart-muted"
        )
    )
    y += 24
    svg.append(
        f'<line x1="{panel_x+20}" y1="{y:.1f}" x2="{panel_x+70}" y2="{y:.1f}" class="chart-median" />'
    )
    svg.append(
        _text(panel_x + 80, y + 4, "median MC path", size=12, css_class="chart-muted")
    )
    y += 24
    svg.append(
        f'<rect x="{panel_x+20}" y="{y-10:.1f}" width="50" height="14" class="chart-legend-box" />'
    )
    svg.append(
        _text(
            panel_x + 80,
            y + 2,
            "10-90 percentile envelope",
            size=12,
            css_class="chart-muted",
        )
    )
    y += 24
    svg.append(
        f'<line x1="{panel_x+20}" y1="{y:.1f}" x2="{panel_x+70}" y2="{y:.1f}" class="chart-path-a" />'
    )
    svg.append(
        _text(
            panel_x + 80, y + 4, "individual MC paths", size=12, css_class="chart-muted"
        )
    )

    svg.append(
        _text(
            90,
            height - 24,
            f"Generated {datetime.now(timezone.utc).isoformat()} from live account snapshot history.",
            size=12,
            css_class="chart-muted",
        )
    )
    svg.append("</svg>")
    out_path = data_file(out_path, ".svg")
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text("\n".join(svg), encoding="utf-8")


def main() -> int:
    args = parse_args()
    args.json_out = data_file(args.json_out)
    args.svg_out = data_file(args.svg_out, ".svg")
    if args.snapshot:
        args.snapshot = data_file(args.snapshot)
    if args.log:
        args.log = data_file(args.log, ".log", ".txt")
    if args.log and os.path.exists(args.log):
        raw_equity = _load_live_equity_from_log(
            args.log, args.snapshot, since=str(args.since or "")
        )
        source_kind = "account_snapshot.log"
    else:
        raw_equity = _load_live_equity_series(
            args.history, args.snapshot, since=str(args.since or "")
        )
        source_kind = "account_history.json"
    if len(raw_equity) < 10:
        raise SystemExit(
            "Need at least 10 live equity samples to build Monte Carlo chart"
        )
    full_daily_equity = _daily_last_equity(raw_equity)
    if len(full_daily_equity) < 10:
        raise SystemExit(
            "Need at least 10 daily live equity samples to build Monte Carlo chart"
        )
    equity, window_meta = _select_contiguous_window(full_daily_equity)
    if len(equity) < 10:
        raise SystemExit(
            "Need at least 10 daily samples in the contiguous live window to build Monte Carlo chart"
        )

    returns = _returns_from_equity(equity)
    if len(returns) < 10:
        raise SystemExit(
            "Need at least 10 live return periods to build Monte Carlo chart"
        )

    visible_paths = resampled_return_paths(
        returns.to_numpy(dtype=float, copy=False),
        paths=int(args.paths),
        block_len=int(args.block_len),
        seed=int(args.seed),
    )
    summary = monte_carlo_daily_return_summary(
        returns,
        paths=int(args.mc_summary_paths),
        block_len=int(args.block_len),
        seed=int(args.seed),
    )
    summary["mc_source"] = "live_account_daily_returns"

    metrics = _metrics_from_returns(returns)
    snapshot = (
        _read_json(args.snapshot)
        if args.snapshot and os.path.exists(args.snapshot)
        else {}
    )
    snapshot_total_delta_pct = 0.0
    if isinstance(snapshot, dict):
        try:
            snapshot_total_delta_pct = float(
                snapshot.get("total_delta_pct", 0.0) or 0.0
            )
        except Exception:
            snapshot_total_delta_pct = 0.0

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "history_path": str(args.history),
        "log_path": str(args.log),
        "snapshot_path": str(args.snapshot),
        "source_kind": source_kind,
        "since": str(args.since or ""),
        "config": {
            "block_len": int(args.block_len),
            "visible_paths": int(args.paths),
            "summary_paths": int(args.mc_summary_paths),
            "seed": int(args.seed),
        },
        "history_summary": {
            "raw_points": int(len(raw_equity)),
            "daily_points": int(len(full_daily_equity)),
            "start_ts": pd.Timestamp(full_daily_equity.index[0]).isoformat(),
            "end_ts": pd.Timestamp(full_daily_equity.index[-1]).isoformat(),
            "start_equity": float(full_daily_equity.iloc[0]),
            "end_equity": float(full_daily_equity.iloc[-1]),
            "total_return_pct": float(
                (full_daily_equity.iloc[-1] / full_daily_equity.iloc[0] - 1.0) * 100.0
            ),
            "window_meta": window_meta,
        },
        "mc_window_summary": {
            "points": int(len(equity)),
            "return_periods": int(len(returns)),
            "start_ts": pd.Timestamp(equity.index[0]).isoformat(),
            "end_ts": pd.Timestamp(equity.index[-1]).isoformat(),
            "start_equity": float(equity.iloc[0]),
            "end_equity": float(equity.iloc[-1]),
            "total_return_pct": float(metrics["total_return_pct"]),
            "ann_return_pct": float(metrics["ann_return_pct"]),
            "sharpe": float(metrics["sharpe"]),
            "max_dd_pct": float(metrics["max_dd_pct"]),
            "periods_per_year": float(metrics["periods_per_year"]),
        },
        "snapshot_summary": {
            "ts": snapshot.get("ts") if isinstance(snapshot, dict) else None,
            "equity": snapshot.get("equity") if isinstance(snapshot, dict) else None,
            "total_delta_pct": snapshot_total_delta_pct,
        },
        "equity_index": [pd.Timestamp(ts).isoformat() for ts in equity.index],
        "equity_curve": [float(v) for v in equity.to_list()],
        "daily_return_index": [pd.Timestamp(ts).isoformat() for ts in returns.index],
        "daily_returns": [float(v) for v in returns.to_list()],
        "monte_carlo_summary": summary,
    }

    Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.json_out).write_text(json.dumps(payload, indent=2), encoding="utf-8")

    render_svg(
        equity=equity,
        sample_paths=visible_paths,
        summary=summary,
        meta={
            "points": int(len(equity)),
            "periods": int(len(returns)),
            "window_start": pd.Timestamp(equity.index[0]).strftime("%Y-%m-%d"),
            "window_end": pd.Timestamp(equity.index[-1]).strftime("%Y-%m-%d"),
            "start_equity": float(equity.iloc[0]),
            "end_equity": float(equity.iloc[-1]),
            "realized_total_return_pct": float(metrics["total_return_pct"]),
            "realized_ann_return_pct": float(metrics["ann_return_pct"]),
            "realized_sharpe": float(metrics["sharpe"]),
            "realized_max_dd_pct": float(metrics["max_dd_pct"]),
            "block_len": int(args.block_len),
            "summary_paths": int(args.mc_summary_paths),
            "visible_paths": int(args.paths),
            "snapshot_total_delta_pct": float(snapshot_total_delta_pct),
        },
        out_path=args.svg_out,
    )

    print(f"Saved JSON: {args.json_out}")
    print(f"Saved SVG: {args.svg_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
