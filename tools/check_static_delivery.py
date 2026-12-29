#!/usr/bin/env python3
"""Validate static delivery settings for fast WhiteNoise serving."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@dataclass
class CheckResult:
    level: str  # ok, warn, fail
    message: str


def _load_django_settings(settings_module: str):
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", settings_module)
    django = importlib.import_module("django")
    django.setup()
    from django.conf import settings

    return settings


def _get_staticfiles_backend(settings) -> tuple[str, str]:
    storages = getattr(settings, "STORAGES", None)
    if isinstance(storages, dict):
        static_cfg = storages.get("staticfiles", {})
        if isinstance(static_cfg, dict):
            backend = static_cfg.get("BACKEND")
            if backend:
                return backend, "STORAGES['staticfiles'].BACKEND"
    backend = getattr(settings, "STATICFILES_STORAGE", "")
    return backend, "STATICFILES_STORAGE"


def _count_files(root: Path, suffix: str) -> int:
    return sum(1 for _ in root.rglob(f"*{suffix}"))


def _manifest_has_hashed_outputs(manifest_path: Path) -> bool:
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    paths = payload.get("paths")
    if not isinstance(paths, dict):
        return False
    hashed_pattern = re.compile(r"\.[0-9a-f]{8,}\.")
    return any(isinstance(v, str) and hashed_pattern.search(v) for v in paths.values())


def _run_collectstatic(python_bin: str) -> bool:
    # Do not let a CLI option select an arbitrary program. Invoke this
    # checker with the desired virtual environment's interpreter.
    if python_bin not in {
        sys.executable,
        os.path.basename(sys.executable),
        "python",
        "python3",
        "python3.11",
    }:
        raise ValueError("Use the active Python environment for static collection")
    cmd = [sys.executable, str(REPO_ROOT / "manage.py"), "collectstatic", "--noinput"]
    res = subprocess.run(cmd, cwd=str(REPO_ROOT))
    return res.returncode == 0


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Check static delivery pipeline for production."
    )
    ap.add_argument(
        "--settings", default="config.settings", help="Django settings module."
    )
    ap.add_argument(
        "--collectstatic",
        action="store_true",
        help="Run collectstatic before checking compressed outputs.",
    )
    ap.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings as failures.",
    )
    ap.add_argument(
        "--python-bin",
        default=sys.executable,
        help="Use the active interpreter path or its Python command name.",
    )
    return ap.parse_args()


def _record(results: List[CheckResult], level: str, message: str):
    results.append(CheckResult(level=level, message=message))


def main() -> int:
    args = parse_args()
    results: List[CheckResult] = []

    try:
        settings = _load_django_settings(args.settings)
    except Exception as exc:
        _record(
            results, "fail", f"Could not load Django settings '{args.settings}': {exc}"
        )
        for r in results:
            print(f"[{r.level.upper()}] {r.message}")
        return 1

    middleware = list(getattr(settings, "MIDDLEWARE", []))
    sec = "django.middleware.security.SecurityMiddleware"
    wn = "whitenoise.middleware.WhiteNoiseMiddleware"
    if (
        sec in middleware
        and wn in middleware
        and middleware.index(wn) > middleware.index(sec)
    ):
        _record(
            results,
            "ok",
            "WhiteNoise middleware is enabled and ordered after SecurityMiddleware.",
        )
    else:
        _record(
            results,
            "fail",
            "WhiteNoise middleware missing or ordered incorrectly in MIDDLEWARE.",
        )

    backend, backend_src = _get_staticfiles_backend(settings)
    if backend == EXPECTED_STORAGE:
        _record(
            results,
            "ok",
            f"Static files backend uses {backend_src} = {EXPECTED_STORAGE}.",
        )
    else:
        _record(
            results,
            "fail",
            f"Static backend is '{backend}' via {backend_src}; expected {EXPECTED_STORAGE}.",
        )

    try:
        import brotli  # noqa: F401

        _record(
            results, "ok", "Brotli module is importable ('.br' generation available)."
        )
    except Exception as exc:
        _record(results, "fail", f"Brotli module not importable: {exc}")

    if getattr(settings, "DEBUG", True):
        _record(
            results,
            "warn",
            "DEBUG is True; production static caching behavior is not fully active.",
        )
    else:
        _record(results, "ok", "DEBUG is False (production static behavior active).")

    if args.collectstatic:
        if _run_collectstatic(args.python_bin):
            _record(results, "ok", "collectstatic completed successfully.")
        else:
            _record(results, "fail", "collectstatic failed.")

    static_root = Path(str(getattr(settings, "STATIC_ROOT", "")))
    if static_root.exists():
        gz_count = _count_files(static_root, ".gz")
        br_count = _count_files(static_root, ".br")
        if gz_count > 0:
            _record(
                results, "ok", f"Found {gz_count} gzip-compressed static artifacts."
            )
        else:
            _record(
                results,
                "warn",
                "No '.gz' compressed artifacts found under STATIC_ROOT.",
            )
        if br_count > 0:
            _record(
                results, "ok", f"Found {br_count} Brotli-compressed static artifacts."
            )
        else:
            _record(
                results,
                "warn",
                "No '.br' compressed artifacts found under STATIC_ROOT.",
            )

        manifest_path = static_root / "staticfiles.json"
        if manifest_path.exists() and _manifest_has_hashed_outputs(manifest_path):
            _record(results, "ok", "Manifest contains hashed static output filenames.")
        else:
            _record(
                results,
                "warn",
                "Hashed manifest outputs not detected (run collectstatic in production mode).",
            )
    else:
        _record(
            results,
            "warn",
            f"STATIC_ROOT does not exist yet: {static_root}. Run collectstatic before deploy.",
        )

    failed = sum(1 for r in results if r.level == "fail")
    warnings = sum(1 for r in results if r.level == "warn")
    if args.strict:
        failed += warnings

    for r in results:
        print(f"[{r.level.upper()}] {r.message}")
    print(
        f"\nSummary: ok={sum(1 for r in results if r.level == 'ok')} warn={warnings} fail={sum(1 for r in results if r.level == 'fail')}"
    )
    if args.strict:
        print("Strict mode: warnings count as failures.")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
