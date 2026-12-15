import os
import sys

from server.wifi_utils._wifi_backend_interface import _WiFiBackendInterface
from server.wifi_utils._subprocess_helpers import _ok, _run


def _nmcli_environment() -> dict[str, str]:
    env = os.environ.copy()
    if not getattr(sys, "frozen", False):
        return env

    original_library_path = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if original_library_path:
        env["LD_LIBRARY_PATH"] = original_library_path
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


class _LinuxWiFiBackend(_WiFiBackendInterface):
    def __init__(self):
        super().__init__("linux")

    def current_ssid(self) -> str:
        output = _run("nmcli", "-t", "-f", "active,ssid", "dev", "wifi", env=_nmcli_environment())
        for line in output.splitlines():
            if line.startswith("yes:"):
                return line.split(":", 1)[1].strip()
        return ""

    def scan_ssids(self) -> set[str]:
        output = _run(
            "nmcli",
            "-t",
            "--escape",
            "no",
            "-f",
            "SSID",
            "dev",
            "wifi",
            "list",
            "--rescan",
            "yes",
            env=_nmcli_environment(),
            timeout_sec=20,
        )
        return {line.strip() for line in output.splitlines() if line.strip()}

    def disconnect(self) -> bool:
        cur_ssid = self.current_ssid()
        if cur_ssid:
            return _ok("nmcli", "device", "disconnect", cur_ssid, env=_nmcli_environment())
        return False

    def connect(self, ssid: str, password: str | None = None) -> bool:
        if password:
            return _ok(
                "nmcli",
                "--wait",
                "30",
                "d",
                "wifi",
                "connect",
                ssid,
                "password",
                password,
                env=_nmcli_environment(),
                timeout_sec=35,
            )
        return _ok(
            "nmcli",
            "--wait",
            "30",
            "d",
            "wifi",
            "connect",
            ssid,
            env=_nmcli_environment(),
            timeout_sec=35,
        )

    def delete_temp_profiles(self) -> bool:
        return True
