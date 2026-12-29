import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.core.management.base import BaseCommand

from core.views import _compute_home_payload_live


class Command(BaseCommand):
    help = "Precompute homepage payload into data/home_payload.json for fast frontend rendering."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            default="data/home_payload.json",
            help="Output JSON path (default: data/home_payload.json)",
        )
        parser.add_argument(
            "--no-benchmark-candles-fallback",
            action="store_true",
            help="Do not rebuild benchmark ranking from candle cache if Redis is unavailable.",
        )
        parser.add_argument(
            "--skip-minify-static",
            action="store_true",
            help="Skip static minification checks for app_main.js/style.css.",
        )

    def _is_stale(self, src: Path, dst: Path) -> bool:
        try:
            if not src.exists():
                return False
            if not dst.exists():
                return True
            return src.stat().st_mtime > dst.stat().st_mtime
        except Exception:
            return False

    def _run_tool(self, cmd: list[str]) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(settings.BASE_DIR),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
        except Exception as e:
            return False, str(e)
        if proc.returncode == 0:
            return True, ""
        err = (proc.stderr or proc.stdout or "").strip()
        return False, err

    def _candidate_cmds(self, kind: str, src: Path, out_tmp: Path) -> list[list[str]]:
        root = Path(settings.BASE_DIR)
        node_bin = root / "node_modules" / ".bin"
        npx = shutil.which("npx")
        cmds: list[list[str]] = []
        if kind == "js":
            local = node_bin / "terser"
            if local.exists():
                cmds.append([str(local), str(src), "-c", "-m", "-o", str(out_tmp)])
            if shutil.which("terser"):
                cmds.append(["terser", str(src), "-c", "-m", "-o", str(out_tmp)])
            if npx:
                cmds.append(
                    ["npx", "--yes", "terser", str(src), "-c", "-m", "-o", str(out_tmp)]
                )
        elif kind == "css":
            local = node_bin / "cleancss"
            if local.exists():
                cmds.append([str(local), "-o", str(out_tmp), str(src)])
            if shutil.which("cleancss"):
                cmds.append(["cleancss", "-o", str(out_tmp), str(src)])
            if npx:
                cmds.append(
                    ["npx", "--yes", "clean-css-cli", "-o", str(out_tmp), str(src)]
                )
        return cmds

    def _minify_one(self, kind: str, src_rel: str, dst_rel: str) -> tuple[bool, str]:
        src = Path(settings.BASE_DIR) / src_rel
        dst = Path(settings.BASE_DIR) / dst_rel
        if not self._is_stale(src, dst):
            return False, "up_to_date"

        dst.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix=f".{dst.stem}.", suffix=".tmp", dir=str(dst.parent), delete=False
        ) as tf:
            tmp_path = Path(tf.name)
        try:
            last_err = "no minifier available"
            for cmd in self._candidate_cmds(kind, src, tmp_path):
                ok, err = self._run_tool(cmd)
                if ok:
                    os.replace(str(tmp_path), str(dst))
                    return True, "ok"
                if err:
                    last_err = err
            return False, last_err
        finally:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass

    def _maybe_minify_static(self) -> None:
        # Keep this safe/non-blocking for the per-minute cron job:
        # only minify when source changed and never fail payload generation.
        jobs = [
            ("css", "static/css/style.css", "static/css/style.min.css"),
            ("js", "static/js/app_main.js", "static/js/app_main.min.js"),
        ]
        for kind, src_rel, dst_rel in jobs:
            changed, info = self._minify_one(kind, src_rel, dst_rel)
            if changed:
                self.stdout.write(
                    self.style.SUCCESS(f"minified {src_rel} -> {dst_rel}")
                )
            elif info not in {"up_to_date", "ok"}:
                self.stdout.write(
                    self.style.WARNING(f"static minify skipped for {src_rel}: {info}")
                )

    def handle(self, *args, **opts):
        out_rel = str(opts.get("output") or "data/home_payload.json").strip()
        out_path = out_rel
        if not os.path.isabs(out_path):
            out_path = os.path.join(settings.BASE_DIR, out_rel)

        use_fallback = not bool(opts.get("no_benchmark_candles_fallback"))
        payload = _compute_home_payload_live(
            use_benchmark_candles_fallback=use_fallback
        )
        doc = {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }

        out_dir = os.path.dirname(out_path) or "."
        os.makedirs(out_dir, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(
            prefix=".home_payload.", suffix=".tmp", dir=out_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=True, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, out_path)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except Exception:
                pass

        try:
            cache.set("home_payload_v1", payload, 20)
        except Exception:
            pass

        if not bool(opts.get("skip_minify_static")):
            try:
                self._maybe_minify_static()
            except Exception:
                pass

        self.stdout.write(self.style.SUCCESS(f"saved home payload -> {out_path}"))
