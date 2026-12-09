import subprocess
from collections.abc import Mapping

COMMAND_TIMEOUT = 8


def _run(
    *cmd: str,
    env: Mapping[str, str] | None = None,
) -> str:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=COMMAND_TIMEOUT,
            env=env,
        )
        return completed.stdout or ""
    except Exception:
        return ""


def _ok(*cmd: str, env: Mapping[str, str] | None = None) -> bool:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=COMMAND_TIMEOUT,
            env=env,
        )
        return completed.returncode == 0
    except Exception:
        return False
