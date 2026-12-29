# Contributing

Start with the README setup. Keep changes focused and include regression tests. Run these checks in sequence from the project root.

```bash
python -m pip check
python -m black --workers 1 --check .
python tools/run_tests.py
node --check static/js/app_main.js
```

The runner uses disposable settings, clears inherited variables and blocks socket connections in the test interpreter. Use synthetic fixtures and mocked HTTP and WebSocket boundaries, including for subprocesses. Do not rely on a local environment file, running workers, account state or a broker connection.

For research changes, include input schema, candle interval, time zone, warmup, sample boundaries, transaction costs and expected signal differences. Exercise both directions, missing quotes, rejected orders, stale data and stop precedence where applicable. Keep optimizer and live rules aligned. Never attach credentials, real orders, contact details or a database to an issue.

Submit a focused change with its test results and provenance. Retain Apache-2.0 notices, third-party terms and action pins. Update both the human-readable dependency pins and matching distribution hashes when changing packages. Report vulnerabilities privately as described in SECURITY.md.

The maintainer imports accepted changes into the source repository and synchronizes a reviewed snapshot. The synchronization scripts are maintained here for transparency. They are unnecessary for running your own installation.
