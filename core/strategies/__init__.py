# core/strategies/__init__.py
# ---------------------------------------------------------------------
# Unified strategy registry for daxsnack.
#
# A "strategy" here is one of:
#   • A RUNNER  : callable(df, initial_capital, **kwargs) -> dict(stats)
#   • A FACTORY : callable(**kwargs) -> RUNNER
#   • A module-level STRATEGIES dict[strategy_name] = RUNNER or FACTORY
#
# We auto-discover modules in this package (files next to this __init__.py)
# and collect anything exposed as:
#   - STRATEGIES (preferred),
#   - get_strategy / STRATEGY_NAME,
#   - register(registry: dict) (optional helper in a module).
#
# The registry maps a user-visible name -> FACTORY (preferred) or RUNNER.
# When calling, callers should do:
#     entry = REGISTRY[name]
#     try:
#         runner = entry()          # FACTORY -> RUNNER
#     except TypeError:
#         runner = entry            # already a RUNNER
#     stats = runner(df, initial_capital, **kwargs)
#
# This file is intentionally import-safe in non-Django contexts.

from __future__ import annotations

import importlib
import inspect
import pkgutil
from typing import Callable, Dict, Any

REGISTRY: Dict[str, Callable[..., Any]] = {}


def _maybe_add_from_module(mod, registry: Dict[str, Callable[..., Any]]):
    """
    Extract strategies from a single imported module and merge into registry.
    """
    # 1) Preferred: module-level STRATEGIES mapping
    strategies = getattr(mod, "STRATEGIES", None)
    if isinstance(strategies, dict):
        for k, v in strategies.items():
            if callable(v):
                registry[k] = v

    # 2) get_strategy + STRATEGY_NAME
    get_strategy = getattr(mod, "get_strategy", None)
    strat_name = getattr(mod, "STRATEGY_NAME", None)
    if callable(get_strategy) and isinstance(strat_name, str):
        registry[strat_name] = get_strategy

    # 3) allow a custom register(registry) hook
    register = getattr(mod, "register", None)
    if callable(register):
        register(registry)


def _discover() -> Dict[str, Callable[..., Any]]:
    """
    Walk this package and auto-import strategy modules.
    """
    registry: Dict[str, Callable[..., Any]] = {}

    pkg_name = __name__  # "core.strategies"
    pkg = importlib.import_module(pkg_name)
    pkg_path = getattr(pkg, "__path__", None)
    if not pkg_path:
        return registry

    for finder, modname, ispkg in pkgutil.iter_modules(pkg_path):
        if ispkg:
            # subpackages are allowed; import and try to register
            fq = f"{pkg_name}.{modname}"
            try:
                subpkg = importlib.import_module(fq)
                _maybe_add_from_module(subpkg, registry)
            except Exception:
                # ignore a bad subpackage; keep discovery resilient
                pass
            continue

        # skip private/dunder and base modules that aren’t strategies
        if modname.startswith("_"):
            continue
        if modname in {"base"}:
            # a shared base mixin/utils module
            continue

        fq = f"{pkg_name}.{modname}"
        try:
            mod = importlib.import_module(fq)
            _maybe_add_from_module(mod, registry)
        except Exception:
            # keep discovery resilient; just skip broken modules
            continue

    return registry


def get_registry(debug: bool = False) -> Dict[str, Callable[..., Any]]:
    """
    Build (or return) the global registry.
    """
    global REGISTRY
    if REGISTRY:
        return REGISTRY
    REGISTRY = _discover()

    # Minimal sanity: if nothing discovered but the package contains
    # at least volume_second_entry, import it explicitly (useful in dev).
    if not REGISTRY:
        try:
            vse = importlib.import_module("core.strategies.volume_second_entry")
            _maybe_add_from_module(vse, REGISTRY)
        except Exception:
            pass

    if debug:
        print(
            f"[DBG] Loaded strategy registry with {len(REGISTRY)} entries from core.strategies"
        )
        for name in sorted(REGISTRY.keys()):
            entry = REGISTRY[name]
            kind = "factory"
            try:
                sig = inspect.signature(entry)
                if (
                    len(sig.parameters) >= 2
                    and "df" in sig.parameters
                    and "initial_capital" in sig.parameters
                ):
                    kind = "runner"
            except Exception:
                pass
            print(f"[DBG]  • {name} ({kind})")

    if not REGISTRY:
        raise RuntimeError(
            "No strategies discovered in core.strategies (registry is empty)."
        )

    return REGISTRY
