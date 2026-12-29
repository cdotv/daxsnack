"""Fresh installation on a disposable SQLite database, with outbound sockets blocked."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class SelfHostingTests(unittest.TestCase):
    def test_install_and_render(self):
        code = """
import os, sys, secrets, tempfile
from pathlib import Path
from tools.run_tests import deny_connections
sys.addaudithook(deny_connections)
os.environ.update(
    SECRET_KEY=secrets.token_urlsafe(64),
    DJANGO_SETTINGS_MODULE="config.settings",
    ALLOWED_HOSTS="testserver",
    DEBUG="false",
    DB_ENGINE="sqlite",
    SECURE_HSTS_SECONDS="3600",
    SECURE_HSTS_INCLUDE_SUBDOMAINS="true", SECURE_HSTS_PRELOAD="true",
    RATELIMIT_REDIS_URL="redis://localhost:6379/15",
    SITE_URL="https://testserver",
)
import decouple
decouple.config.config=decouple.Config(decouple.RepositoryEmpty())
import django
from django.conf import settings
settings.DATABASES["default"]["NAME"]=":memory:"
settings.STATIC_ROOT=Path(os.environ["HOME"])/"staticfiles"
django.setup()
from django.core.management import call_command,get_commands,load_command_class
from django.test import Client
call_command("check",deploy=True,fail_level="WARNING")
call_command("migrate",interactive=False,verbosity=0)
call_command("collectstatic",interactive=False,verbosity=0)
for command, package in get_commands().items():
    if package=="core":
        load_command_class(package,command)
response=Client().get("/", secure=True)
if response.status_code!=200 or b"ds-data" not in response.content:
    raise RuntimeError("The installed dashboard failed to render")
"""
        with tempfile.TemporaryDirectory() as home:
            subprocess.run(
                [sys.executable, "-c", code],
                env={
                    "HOME": home,
                    "PATH": "/usr/bin:/bin",
                    "OPENBLAS_NUM_THREADS": "1",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONUTF8": "1",
                },
                cwd=Path(__file__).resolve().parents[1],
                check=True,
                timeout=120,
            )
