import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.urls import Resolver404, resolve

from core.models import Subscription
from core.privacy import subscriber_log_id

ROOT = Path(__file__).resolve().parents[1]


@override_settings(SECRET_KEY=os.urandom(40).hex())
class TestOperationalSecurity(SimpleTestCase):
    def test_django_admin_is_not_installed_or_routable(self):
        self.assertNotIn("django.contrib.admin", settings.INSTALLED_APPS)
        for path in ("/admin", "/admin/", "/admin/login/"):
            with self.subTest(path=path), self.assertRaises(Resolver404):
                resolve(path)

    def test_subscriber_log_identifier_is_stable_and_hides_address(self):
        email = "Sensitive.Person@example.com"
        identifier = subscriber_log_id(email)

        self.assertEqual(identifier, subscriber_log_id(email.lower()))
        self.assertTrue(identifier.startswith("subscriber:"))
        self.assertNotIn("sensitive", identifier)
        self.assertNotIn("example", identifier)
        self.assertNotIn("@", identifier)

    def test_subscription_string_does_not_expose_email(self):
        subscription = Subscription(email="private@example.com", is_active=True)
        rendered = str(subscription)

        self.assertNotIn("private@example.com", rendered)
        self.assertIn("active", rendered)

    def test_private_umask_creates_owner_only_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "runtime-secret.json"
            code = (
                "from pathlib import Path; "
                "from core.file_security import apply_private_umask; "
                "apply_private_umask(); "
                f"Path({str(target)!r}).write_text('secret', encoding='utf-8')"
            )
            subprocess.run(
                [sys.executable, "-c", code],
                cwd=ROOT,
                check=True,
                capture_output=True,
                text=True,
            )

            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_cron_uses_private_umask_and_bounded_log_retention(self):
        crontab = (ROOT / "current_crontab_ds2.txt").read_text(encoding="utf-8")
        rotation = (ROOT / "ops" / "logrotate.conf").read_text(encoding="utf-8")

        self.assertIn("BASH_ENV=/srv/daxsnack/ops/cron_env.sh", crontab)
        self.assertIn("logrotate.conf", crontab)
        self.assertIn("rotate 14", rotation)
        self.assertIn("maxsize 10M", rotation)
        self.assertIn("compress", rotation)

    def test_hardening_skips_only_transient_stream_health_snapshots(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "app"
            health = root / "data" / "stream_health"
            health.mkdir(parents=True)
            logs = Path(temp_dir) / "logs"
            logs.mkdir()
            snapshot = health / "vse_entries.json"
            pending = health / f"{snapshot.name}.123.456.{'a' * 32}.tmp"
            other = root / "data" / pending.name
            log = logs / "stream.log"
            for path in (snapshot, pending, other, log):
                path.touch()
                path.chmod(0o400)

            subprocess.run(
                ["bash", ROOT / "ops" / "harden_permissions.sh", root, logs], check=True
            )

            self.assertEqual(stat.S_IMODE(pending.stat().st_mode), 0o400)
            for path in (snapshot, other, log):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
            self.assertEqual(stat.S_IMODE(health.stat().st_mode), 0o700)

    def test_hardening_reports_chmod_failure_on_permanent_snapshot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            health = root / "data" / "stream_health"
            health.mkdir(parents=True)
            (health / "benchmarks.json").touch()
            chmod = root / "chmod"
            chmod.write_text(
                "#!/bin/bash\n"
                'for path in "$@"; do\n'
                '    if [[ "$path" == */benchmarks.json ]]; then\n'
                '        echo "snapshot chmod failed" >&2\n'
                "        exit 1\n"
                "    fi\n"
                "done\n"
            )
            chmod.chmod(0o700)
            result = subprocess.run(
                ["bash", ROOT / "ops" / "harden_permissions.sh", root],
                env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("snapshot chmod failed", result.stderr)

    def test_hardening_script_protects_files_created_after_it_runs(self):
        if subprocess.run(["which", "setfacl"], capture_output=True).returncode != 0:
            self.skipTest("setfacl is not installed")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "app"
            log_dir = Path(temp_dir) / "logs"
            (root / "data").mkdir(parents=True)
            log_dir.mkdir()
            subprocess.run(
                ["bash", ROOT / "ops" / "harden_permissions.sh", root, log_dir],
                check=True,
            )
            created_log = log_dir / "created-by-supervisor.log"
            subprocess.run(
                ["bash", "-c", f"umask 022; touch {str(created_log)!r}"],
                check=True,
            )

            self.assertEqual(stat.S_IMODE(created_log.stat().st_mode), 0o600)
