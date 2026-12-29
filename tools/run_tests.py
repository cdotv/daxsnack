"""Run the complete offline test suite with disposable settings and no live secrets."""

import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path


def deny_connections(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise PermissionError("Network access is disabled during offline tests")


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    os.chdir(root)
    with tempfile.TemporaryDirectory() as home:
        os.environ.clear()
        os.environ.update(
            {
                "HOME": home,
                "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                "LC_ALL": "C",
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "BLACK_NUM_WORKERS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "NUMEXPR_NUM_THREADS": "1",
                "SECRET_KEY": secrets.token_urlsafe(50),
                "DJANGO_SETTINGS_MODULE": "config.devsettings",
                "ALLOWED_HOSTS": "testserver,localhost,127.0.0.1",
                "DEBUG": "true",
                "DB_NAME": "offline",
                "DB_HOST": "localhost",
                "DB_USER": "offline",
                "DB_PASSWORD": "",
                "EMAIL_HOST": "localhost",
                "EMAIL_PORT": "587",
                "EMAIL_USE_TLS": "true",
                "EMAIL_HOST_USER": "offline@example.com",
                "EMAIL_HOST_PASSWORD": "",
                "DEFAULT_FROM_EMAIL": "offline@example.com",
                "NOTIFY_EMAIL": "",
                "REDIS_SOCKET": str(Path(home) / "redis.sock"),
                "RATELIMIT_REDIS_URL": "redis://localhost:6379/15",
                "CAPITAL_API_KEY": "",
                "CAPITAL_USERNAME": "",
                "CAPITAL_ID": "",
                "CAPITAL_PASSWORD": "",
                "CAPITAL_ENV": "demo",
                "CAPITAL_LIVE_ACCESS_ENABLED": "false",
                "CAPITAL_LIVE_NEW_TRADES_ENABLED": "false",
            }
        )
        sys.addaudithook(deny_connections)
        import decouple

        decouple.config.config = decouple.Config(decouple.RepositoryEmpty())
        import django

        django.setup()
        suite = unittest.defaultTestLoader.discover("tests")
        return not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    sys.exit(main())
