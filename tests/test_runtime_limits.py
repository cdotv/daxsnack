import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LIMIT_KEYS = (
    "TRADING_SYSTEM_NUMERIC_THREADS",
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in LIMIT_KEYS:
        env.pop(key, None)
    return env


def test_runtime_helper_caps_numeric_thread_pools_before_numpy_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; "
            "from core.runtime_limits import apply_process_thread_env_defaults; "
            "apply_process_thread_env_defaults(); "
            "import numpy, pandas; "
            "print('|'.join(os.environ.get(k, '') for k in "
            "('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS','VECLIB_MAXIMUM_THREADS'))); "
            "print([line.strip() for line in open('/proc/self/status') if line.startswith('Threads:')][0])",
        ],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )

    lines = proc.stdout.strip().splitlines()
    assert lines[0] == "1|1|1|1|1"
    assert lines[1] == "Threads:\t1"


def test_runtime_helper_can_leave_numeric_thread_defaults_for_optimizer_hosts() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; "
            "from core.runtime_limits import apply_process_thread_env_defaults; "
            "apply_process_thread_env_defaults(); "
            "print('|'.join(os.environ.get(k, '') for k in "
            "('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS','VECLIB_MAXIMUM_THREADS')))",
        ],
        cwd=str(REPO_ROOT),
        env={**_clean_env(), "TRADING_SYSTEM_NUMERIC_THREADS": "auto"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert proc.stdout.strip() == "||||"


def test_tool_modules_cap_numeric_thread_pools_before_numpy_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import tools.vse_monte_carlo; "
            "import os; "
            "print('|'.join(os.environ.get(k, '') for k in "
            "('OPENBLAS_NUM_THREADS','OMP_NUM_THREADS','MKL_NUM_THREADS','NUMEXPR_NUM_THREADS','VECLIB_MAXIMUM_THREADS'))); "
            "print([line.strip() for line in open('/proc/self/status') if line.startswith('Threads:')][0])",
        ],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
    )

    lines = proc.stdout.strip().splitlines()
    assert lines[0] == "1|1|1|1|1"
    assert lines[1] == "Threads:\t1"
