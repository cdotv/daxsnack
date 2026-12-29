# Daxsnack

daxsnack is a self-hosted Django dashboard, trading engine and research suite. The same tree contains the strategy registry, signal rules, optimized parameters, historical studies, broker adapter and operations tools. The web server can run without a broker login. The initial dashboard may show no setup until you supply inputs.

## Start a local instance

Use CPython 3.11 on Linux. Install Node.js for the JavaScript regression tests and the system ACL utilities for the permission tests. Run commands from the project root as an unprivileged user. The hash lock targets Linux x86-64. Start from a clean environment with no inherited broker variables.

```bash
umask 077
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r requirements-ci.txt
python -m pip install --require-hashes --no-deps --no-build-isolation -r requirements-ta.txt
python -m pip check
python - <<'PY'
from pathlib import Path
import secrets
with Path(".env").open("x") as env:
    print("SECRET_KEY", secrets.token_urlsafe(64), sep="=", file=env)
    env.write("DEBUG=true\nSITE_URL=http://127.0.0.1:8000\n")
    env.write("ALLOWED_HOSTS=localhost,127.0.0.1\n")
PY
export DJANGO_SETTINGS_MODULE=config.devsettings
python manage.py migrate
python manage.py check
python manage.py runserver 127.0.0.1:8000
```

Open [the local dashboard](http://127.0.0.1:8000/). The setup script refuses to replace an existing environment file. For other platforms, review the distribution hashes and native dependencies before adapting the lock. The split lock builds the source-only ta package with the installed build tools. Runtime and development package lists are in requirements.txt and requirements-dev.txt.

## Architecture

* `config/` supplies settings, routing and WSGI. `core/models.py` and migrations store quotes and subscriptions. Middleware applies canonical redirects and the content security policy.
* `core/views.py` reads a precomputed home payload or builds one from local state. `build_home_payload` refreshes the cache. Redis streams can refresh benchmarks and open trade snapshots. The dashboard renders templates and passes data through Django's JSON script helper to `static/js/app_main.js`. Static files are hashed during collection.
* `core/strategies/` discovers strategy factories and runners. Daily and intraday candles feed signal detection, backtests, portfolio comparisons and the live evaluator. JSON files hold research snapshots and runtime state separately from Django's database.
* `core/management/commands/` contains the operational entry points. Run `python manage.py help` or `python manage.py help COMMAND` to inspect arguments before invoking a command. Stream workers use WebSocket subscriptions and the REST adapter. The web server does not schedule those jobs.
* `tools/` contains optimizers, Monte Carlo analysis, validation tools and repository maintenance scripts. `ops/` contains hardening, log rotation, backfill and recovery instructions.

## Guides

Read [Research and strategies](RESEARCH.md) for a reproducible offline example, data schemas, entry and exit rules, portfolio ranking and optimization. [Operations](OPERATIONS.md) covers configuration, deployment, email, the optional provider, broker integration and recovery. [Contributing](CONTRIBUTING.md) covers tests and changes. Review [security](SECURITY.md) before enabling any network service.

## Provenance and license

Original project [daxsnack](https://daxsnack.com) by Christopher Vogt. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for Apache-2.0 terms and third-party credits. Historical outputs are research records. They do not predict future results.
