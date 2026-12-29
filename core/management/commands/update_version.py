import os
import json
import time
import subprocess
from typing import Optional

from django.core.management.base import BaseCommand
from django.conf import settings


class Command(BaseCommand):
    help = "Write version.json with the current live repo commit count."
    requires_system_checks = []

    def add_arguments(self, parser):
        # Repo path is fixed to the bare repo; CLI --repo is deprecated/no-op.
        parser.add_argument(
            "--repo", default=None, help="(deprecated) ignored; uses bare repo path"
        )
        parser.add_argument("--debug", action="store_true")

    def _commit_count(self, repo_path: str, debug: bool = False) -> Optional[int]:
        try:
            out = subprocess.check_output(
                ["git", "rev-list", "--count", "HEAD"], cwd=repo_path, timeout=5
            )
            return int(out.decode("utf-8").strip())
        except Exception as e1:
            if debug:
                try:
                    self.stderr.write(f"HEAD count failed: {e1}")
                except Exception:
                    pass
            try:
                out = subprocess.check_output(
                    ["git", "rev-list", "--count", "--all"], cwd=repo_path, timeout=5
                )
                return int(out.decode("utf-8").strip())
            except Exception as e2:
                if debug:
                    try:
                        self.stderr.write(f"--all count failed: {e2}")
                    except Exception:
                        pass
                return None

    def handle(self, *args, **opts):
        debug = bool(opts.get("debug"))
        # Always use the central bare repo to reflect all received commits
        repo_path = getattr(settings, "LIVE_REPO_BARE_PATH", str(settings.BASE_DIR))

        if not (isinstance(repo_path, str) and os.path.isdir(repo_path)):
            self.stderr.write(f"Invalid bare repo path: {repo_path}")
            return

        count = self._commit_count(repo_path, debug=debug)
        if not isinstance(count, int):
            self.stderr.write(
                "Could not determine commit count; version.json not updated."
            )
            return

        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        path = os.path.join(str(base_dir), "data", "version.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "version": int(count),
            "ver_str": f"0.{int(count)}",
            "repo": os.path.abspath(repo_path),
            "ts": int(time.time()),
        }
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            self.stdout.write(
                self.style.SUCCESS(f"Version updated → {path} (version=0.{count})")
            )
        except Exception as e:
            self.stderr.write(f"Failed to write {path}: {e}")
