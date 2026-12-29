python - <<'PY'
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings")
import django
django.setup()
from django.conf import settings
print("SETTINGS_MODULE:", os.environ.get("DJANGO_SETTINGS_MODULE"))
print("settings.configured:", settings.configured)

import importlib, inspect
m = importlib.import_module("core.management.commands.fetch_candles")
print("Imported:", m.__name__)
print("Exports:", [n for n in dir(m) if not n.startswith("_")][:25])
PY
