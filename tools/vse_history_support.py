from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional


def _ensure_parent(path: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)


def current_git_sha(repo_root: str) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip()
    return sha or None


def read_json_list(path: str) -> List[Dict[str, Any]]:
    try:
        if not os.path.exists(path) or os.path.getsize(path) <= 0:
            return []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def write_json(path: str, data: Any) -> None:
    _ensure_parent(path)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def append_jsonl(path: str, record: Dict[str, Any]) -> str:
    _ensure_parent(path)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=False))
        f.write("\n")
    return path


def with_common_metadata(record: Dict[str, Any], *, repo_root: str) -> Dict[str, Any]:
    out = dict(record or {})
    out.setdefault("ts", datetime.now(timezone.utc).isoformat())
    sha = current_git_sha(repo_root)
    if sha and "commit_sha" not in out:
        out["commit_sha"] = sha
    return out


def append_strategy_history_record(
    *,
    repo_root: str,
    record: Dict[str, Any],
    legacy_json_relpath: str = "data/strategy_history.json",
    jsonl_relpath: str = "data/strategy_history.jsonl",
) -> Dict[str, str]:
    rec = with_common_metadata(record, repo_root=repo_root)
    jsonl_path = os.path.join(repo_root, jsonl_relpath)
    append_jsonl(jsonl_path, rec)

    legacy_path = os.path.join(repo_root, legacy_json_relpath)
    entries = read_json_list(legacy_path)
    entries.append(rec)
    write_json(legacy_path, entries)
    return {"json": legacy_path, "jsonl": jsonl_path}


def append_override_event_record(
    *,
    repo_root: str,
    record: Dict[str, Any],
    jsonl_relpath: str = "data/override_events.jsonl",
) -> str:
    rec = with_common_metadata(record, repo_root=repo_root)
    return append_jsonl(os.path.join(repo_root, jsonl_relpath), rec)


def append_gate_history_record(
    *,
    repo_root: str,
    record: Dict[str, Any],
    jsonl_relpath: str = "data/instrument_gate_history.jsonl",
) -> str:
    rec = with_common_metadata(record, repo_root=repo_root)
    return append_jsonl(os.path.join(repo_root, jsonl_relpath), rec)
