# Operating Daxsnack

## Configuration

Use environment variables or a private project-root `.env` readable only by the service user. Start from `.env.example`. Replace the examples and generate a different signing secret per installation using the README script. Rotating that key invalidates signed subscription links and sessions. Keep environment files out of backups that get shared. Separate research, demo and production storage, processes, logs, credentials and sockets.

| Setting | Effect |
| --- | --- |
| DEBUG, ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS | Disable debug outside development. Set a comma-separated host list and trusted HTTPS origins. |
| SITE_URL, SITE_NAME, SITE_TITLE, SITE_DESCRIPTION | Set canonical URL, email links and profile text. Review the branded English and German copy, metrics claims and legal text before hosting. |
| CONTACT_EMAIL, SITE_OWNER_NAME, SITE_OWNER_ADDRESS | Public contact destination and legal notice fields. Enter only details intended for visitors. |
| DB_ENGINE, DB_NAME, DB_USER, DB_PASSWORD, DB_HOST, DB_PORT | Local SQLite by default. Select postgres and use a dedicated least-privilege database role for deployment. Development uses a local database. |
| CACHE_BACKEND, RATELIMIT_REDIS_URL | Choose locmem, file or db for ordinary cache. Run `manage.py createcachetable` for db. Use a protected shared Redis instance for production rate limits. |
| REDIS_SOCKET | Export a Unix socket path in the worker environment for live data, independent of the rate-limit URL. Live reads may be unavailable without workers and Redis. |
| EMAIL_BACKEND, EMAIL_HOST, EMAIL_PORT, EMAIL_USE_TLS, EMAIL_TIMEOUT | Console delivery is for isolated development. It prints mail and action links. Select django.core.mail.backends.smtp.EmailBackend with STARTTLS for production. |
| EMAIL_HOST_USER, EMAIL_HOST_PASSWORD, DEFAULT_FROM_EMAIL, EMAIL_FROM_NAME, SUBSCRIBER_LIST_ID, NOTIFY_EMAIL | Align the sender with the authenticated mailbox. Set a list identifier and a private operations mailbox. Verify confirmation and one-click unsubscribe using a controlled test mailbox. |
| SHOW_DAXSNACK_BENCHMARK, SHOW_ACCOUNT_TOTAL_PERFORMANCE, SHOW_EST_ANNUAL_RETURN | Control visibility of performance displays. Review public payloads and endpoint responses even if a panel is hidden. |
| TRADING_SYSTEM_NUMERIC_THREADS, EXECUTION_MIN_RISK_UTILIZATION | Cap numerical workers and set the minimum fraction of planned risk that an order may use. A value of 0.50 means half. |
| LIVE_REPO_BARE_PATH, LIVE_REPO_CHECKOUT_PATH | Leave at the public project root or point only to a repository whose commit subjects may be displayed publicly. |

An optional `TRADING_SYSTEM_HOME_PAYLOAD_PROVIDER` is a dotted import path to a trusted callable accepting one request. It overrides the dashboard input. For example, return a dictionary with a `running_items` list. See `core/setup_provider.py` for the allowed keys, empty defaults, strict JSON and 256 KiB limit. Changing this setting does not configure or disable the trading workers.

## Web deployment

1. Install the locked dependencies in a dedicated environment. Use a non-root service account and a private writable data directory. Back up the database, model files and private runtime data separately. Restrict log access. Never serve the project root.
2. Select `config.settings`, turn debug off, configure the site, SMTP, shared Redis and database. Put a TLS proxy in front of Gunicorn. Accept only trusted hosts. Strip incoming forwarded headers and set the forwarded host and protocol at the proxy. The settings trust the proxy's HTTPS indication.
3. Review migrations, then run the following in the deployment environment. Bind only to loopback. WhiteNoise serves collected, content-hashed assets. Enable HSTS only after verifying HTTPS for the entire domain.

```bash
export DJANGO_SETTINGS_MODULE=config.settings
python manage.py migrate --plan
python manage.py migrate
python manage.py collectstatic --noinput
python manage.py check --deploy
gunicorn --bind 127.0.0.1:8000 --workers 1 config.wsgi:application
```

4. Verify HTTPS redirects, host checks, CSP, static delivery, JSON endpoints, log permissions, rate limits and recovery from backup. Set service resource limits and process supervision. Roll back using the preceding application version and compatible database and data backups.
5. The cron files contain disabled examples with placeholder directories. Review every command and schedule before enabling a job. Many jobs write data, send notifications, restart workers or manage positions. Set timezone and exclusive locks, create private log and state directories and adjust `ops/logrotate.conf`. Run shell scripts through Bash. Review `ops/harden_permissions.sh` before applying it to your own directories. `tools/process_limit_guard.py` and `tools/timeout_notify.py` have operational side effects.

## Broker and workers

No broker is required for the website or offline examples. Supply your own demo API key, identifier and password through the CAPITAL variables in the example file. Market discovery uses CAPITAL_USERNAME. Session authentication uses CAPITAL_ID. Use CAPITAL_ENV=demo. Remove inherited CAPITAL_USE_DEMO or CAPITAL_API_BASE overrides. The explicit base takes precedence, followed by the demo switch and environment selector. The public adapter accepts only the configured provider origins.

* `update_epics` discovers instruments and `fetch_candles` fills local caches. `account_snapshot` writes private financial data. `setup_of_the_day` evaluates candidates and `build_home_payload` refreshes the dashboard. Review notification options first.
* `stream_benchmarks` and `stream_open_trades` refresh snapshots. `stream_vse_entries`, `stream_vse_stops` and `stream_vse_trail_touch` monitor signals and positions. Inspect stale data, reconnect state and subscriptions before enabling dependent workers.
* Treat daily_trade, auto_execute_setup, execute_setup, monitor_vse_exits, place_extreme_stop, update_stop and close_position as order-capable. Demo mode can still change demo positions. Review command help, account selection and permissions before running anything. The execution code checks account funds, risk utilization, size increments, quote freshness, stop distances and order confirmations.
* The public live access switch defaults off for login and management. The separate new-trades switch also defaults off. Access alone can allow management of existing positions after the dual-write date. Enabling both can create live exposure even when the primary feed is demo. Leave both disabled for research. The new-trades switch alone is insufficient to stop management of an existing position.
* If an acknowledgement is missing, stop new submissions, inspect the broker's state and reconcile local files before retrying. Follow [mirror recovery](ops/live_mirror_recovery.txt). Preserve intent files during restarts. Avoid exposing raw broker responses, identifiers or session headers in logs or support requests.

Set SECURE_HSTS_SECONDS only after HTTPS works. Turn on SECURE_HSTS_INCLUDE_SUBDOMAINS only when every subdomain is ready. Set SECURE_HSTS_PRELOAD only for a deployment intended for preloading. The installation test exercises all three in isolation. Their conservative defaults produce deployment warnings until configured.

The historical transcript and patch are reference material. The examples directory contains a historical setup, a dashboard sample without account values and two dry-run records with synthetic sizes, balances and identifiers. Keep them outside worker state. To inspect benchmark data, review the public payload alongside the ranking functions in core/views.py.

## Local input boundaries

Run commands from the project directory. Keep data inputs and outputs beneath the installation in a private directory such as `data/`. Paths cannot contain parent traversal, hidden components or symlinks. Use ordinary JSON files for instruments and parameters, JSON or JSONL for history, CSV for candle caches, and the documented log, JSON and SVG extensions for reports. Create a private temporary directory for scratch work. An operator can name additional dedicated absolute data directories in the process environment with `DAXSNACK_DATA_ROOTS`, separated by the OS path separator. Use only directories you control. Keep credentials, configuration, executable code and shared upload directories outside them. Restrict additional candle repositories with `DAXSNACK_EXTRA_CANDLE_REPO_ROOTS`.

Use the same Python environment for static collection and for the timeout wrapper. The normal scheduler accepts the project's backtest script and management commands. Custom timeout jobs require exact argument arrays in `~/.config/daxsnack/timeout-jobs.json` owned by the operator with mode 0600. For example, `[["/usr/bin/true"]]` allows that single program with no arguments. Use absolute executables and never include passwords. The wrapper logs the program name without its arguments. The process guard accepts a supervisor program or group such as `streams:*`. Select named targets explicitly. The guard checks names against local `supervisorctl status` before restarting any processes. The scheduled `streams:*` group can be restarted without an extra status process under resource pressure.

Scheduled project jobs run in a separate Python session. The wrapper validates each job, sends its options to a fixed child process over standard input, and checks them again before calling the management or backtest entry point. Jobs must run noninteractively. The optimizer and instrument gate also send instrument codes and portfolio filters as data over standard input. Interactive use of `fetch_candles --epic` and `portfolio_compare.py --universe` is unchanged.
