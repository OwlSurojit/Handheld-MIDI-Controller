import subprocess
from collections.abc import Mapping

COMMAND_TIMEOUT = 8


def _run(
    *cmd: str,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = COMMAND_TIMEOUT,
) -> str:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_sec,
            env=env,
        )
        return completed.stdout or ""
    except Exception:
        return ""


def _ok(
    *cmd: str,
    env: Mapping[str, str] | None = None,
    timeout_sec: float = COMMAND_TIMEOUT,
) -> bool:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_sec,
            env=env,
        )
        return completed.returncode == 0
    except Exception:
        return False
