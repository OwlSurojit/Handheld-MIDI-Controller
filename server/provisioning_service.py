import logging
import os
import struct
import threading
import time
from logging.handlers import RotatingFileHandler
from queue import Empty, Full, Queue

from server.runtime_paths import get_user_data_dir
from server.wifi_utils.wifi_backend import WiFiBackend

_LOGGER = logging.getLogger(__name__)
_LOGGER_CONFIGURED = False
_LOG_FILE_NAME = "provisioning.log"
_LOG_MAX_BYTES = 1_000_000
_LOG_BACKUP_COUNT = 2

PROVISIONING_SET_WIFI = 0x10
PROVISIONING_ACK = 0x11

_PROVISIONING_SET_WIFI_PREFIX_FORMAT = "<B6sB33s65s"
_PROVISIONING_SET_WIFI_SIZE = struct.calcsize("<B6sB33s65sI")

_PROVISIONING_ACK_FORMAT = "<B6sB"
_PROVISIONING_ACK_SIZE = struct.calcsize(_PROVISIONING_ACK_FORMAT)

_WIFI_AUTH_OPEN = 0x00
_WIFI_AUTH_WPA2_PSK = 0x01
_CONTROLLER_AP_PREFIX = "MIDI-CTRL-"
_CONTROLLER_AP_PASSWORD = ""
_CONTROLLER_AP_TARGET_IP = "192.168.4.1"
_BROADCAST_MAC = b"\xFF\xFF\xFF\xFF\xFF\xFF"

_PROVISIONING_ACK_STATUS = {
    0x00: "ok",
    0x01: "invalid_payload",
    0x02: "write_failed",
    0x03: "wrong_target",
}


def _configure_logger() -> None:
    global _LOGGER_CONFIGURED
    if _LOGGER_CONFIGURED:
        return

    log_path = os.path.join(get_user_data_dir(), _LOG_FILE_NAME)
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        handler = RotatingFileHandler(
            log_path,
            maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        _LOGGER.addHandler(handler)
    except OSError as exc:
        _LOGGER.addHandler(logging.StreamHandler())
        _LOGGER.error("Could not open provisioning log %s: %s", log_path, exc)

    _LOGGER.setLevel(logging.INFO)
    _LOGGER.propagate = False
    _LOGGER_CONFIGURED = True


class _ProvisioningCommand:
    def __init__(self, packet: bytes, target_ip: str):
        self.packet = packet
        self.target_ip = target_ip


def _fnv1a32(data: bytes) -> int:
    hash_value = 2166136261
    for byte in data:
        hash_value ^= byte
        hash_value = (hash_value * 16777619) & 0xFFFFFFFF
    return hash_value


class ProvisioningService:
    """Owns setup session state and SSID-based provisioning packet flow."""

    def __init__(self, wifi_backend: WiFiBackend):
        _configure_logger()
        self._wifi = wifi_backend
        self._commands: Queue[_ProvisioningCommand] = Queue(maxsize=128)
        self._ack_lock = threading.Lock()
        self._last_ack_time = 0.0
        self._last_ack_status = ""
        self._previous_ssid: str | None = None

    @staticmethod
    def max_packet_size() -> int:
        return max(_PROVISIONING_SET_WIFI_SIZE, _PROVISIONING_ACK_SIZE)

    def current_wifi(self) -> str:
        return self._wifi.current_ssid()

    def start_setup_session(self) -> bool:
        if self._previous_ssid is not None:
            _LOGGER.debug("Setup session is already active")
            return True
        
        if not self._wifi.is_authorized():
            _LOGGER.warning("Setup session could not start: Wi-Fi backend is not authorized")
            return False

        previous_ssid = self._wifi.current_ssid()
        _LOGGER.info(
            "Starting setup session; current network present=%s",
            bool(previous_ssid),
        )
        if previous_ssid and self._wifi.system_is("windows"):
            if not self._wifi.disconnect():
                _LOGGER.warning("Could not disconnect from the current network before setup")

        self._previous_ssid = previous_ssid
        return True

    def end_setup_session(self) -> bool:
        if not self._wifi.delete_temp_profiles():
            _LOGGER.warning("Could not delete temporary Wi-Fi profiles")
        
        if self._previous_ssid is None:
            _LOGGER.info("Setup session ended; no previous network to restore")
            return True

        previous_ssid = self._previous_ssid
        self._previous_ssid = None
        if previous_ssid:
            _LOGGER.info("Restoring the network that was active before setup")
            restored = self._wifi.connect(previous_ssid)
            if restored:
                _LOGGER.info("Previous network restored")
            else:
                _LOGGER.error("Could not restore the previous network")
            return restored
        _LOGGER.info("Setup session ended; no previous network to restore")
        return True

    def list_target_ssids(self) -> list[str]:
        current = self._wifi.current_ssid()
        values: list[str] = []
        if current and not current.startswith(_CONTROLLER_AP_PREFIX):
            values.append(current)
        scan_started = time.monotonic()
        scanned_ssids = self._wifi.scan_ssids()
        for ssid in scanned_ssids:
            if ssid.startswith(_CONTROLLER_AP_PREFIX):
                continue
            if ssid not in values:
                values.append(ssid)
        _LOGGER.info(
            "Listed %d target networks from %d scan results in %.2f seconds",
            len(values),
            len(scanned_ssids),
            time.monotonic() - scan_started,
        )
        return values

    def list_controller_aps(self) -> list[str]:
        scan_started = time.monotonic()
        scanned_ssids = self._wifi.scan_ssids()
        ap_ssids = sorted(ssid for ssid in scanned_ssids if ssid.startswith(_CONTROLLER_AP_PREFIX))
        _LOGGER.info(
            "Found %d controller access points among %d scan results in %.2f seconds",
            len(ap_ssids),
            len(scanned_ssids),
            time.monotonic() - scan_started,
        )
        return ap_ssids

    def provision_access_points(
        self,
        ap_ssids: list[str],
        target_ssid: str,
        target_password: str,
        ack_timeout_sec: float = 8.0,
        connect_timeout_sec: float = 30.0,
    ) -> dict[str, str]:
        """Provision selected controller APs one-by-one using 192.168.4.1 as the target."""
        results: dict[str, str] = {}
        ssid = target_ssid.strip()
        if not ssid:
            _LOGGER.warning("Provisioning was not started: target network name is empty")
            return results
        if len(ap_ssids) == 0:
            _LOGGER.warning("Provisioning was not started: no controller access points were selected")
            return results

        _LOGGER.info(
            "Starting provisioning for %d controller(s); target SSID length=%d, password supplied=%s",
            len(ap_ssids),
            len(ssid.encode("utf-8", errors="ignore")),
            bool(target_password),
        )

        for index, ap_ssid in enumerate(ap_ssids, start=1):
            _LOGGER.info("Connecting to controller %d/%d (%s)", index, len(ap_ssids), ap_ssid)
            connect_started = time.monotonic()
            # Connect to AP
            if not self._wifi.connect(ap_ssid, _CONTROLLER_AP_PASSWORD):
                results[ap_ssid] = "ap_connect_failed"
                _LOGGER.error(
                    "Could not initiate connection to controller AP %s after %.2f seconds",
                    ap_ssid,
                    time.monotonic() - connect_started,
                )
                continue
            
            # Wait until connected
            start_time = time.monotonic()
            while time.monotonic() - start_time <= connect_timeout_sec:
                if self._wifi.current_ssid() == ap_ssid:
                    break
                time.sleep(0.1)
            else:
                results[ap_ssid] = "ap_connect_failed"
                _LOGGER.error(
                    "Connection to controller AP %s was not confirmed within %.2f seconds",
                    ap_ssid,
                    time.monotonic() - connect_started,
                )
                continue
            _LOGGER.info(
                "Connected to controller AP %s in %.2f seconds",
                ap_ssid,
                time.monotonic() - connect_started,
            )
            
            # Schedule sending provisioning request
            previous_ack_time = self._get_last_ack_time()
            if not self.queue_config(ssid, target_password, target_ip=_CONTROLLER_AP_TARGET_IP):
                results[ap_ssid] = "send_failed"
                _LOGGER.error("Could not queue provisioning packet for controller AP %s", ap_ssid)
                continue

            # wait for provision ACK from the controller
            _LOGGER.info(
                "Waiting up to %.2f seconds for controller %s acknowledgement",
                ack_timeout_sec,
                ap_ssid,
            )
            ack_started = time.monotonic()
            ack_status = self._wait_for_next_ack(previous_ack_time, ack_timeout_sec)
            results[ap_ssid] = ack_status or "ack_timeout"
            if ack_status is None:
                _LOGGER.error(
                    "No provisioning acknowledgement received from controller %s within %.2f seconds",
                    ap_ssid,
                    time.monotonic() - ack_started,
                )
            elif ack_status == "ok":
                _LOGGER.info("Controller %s accepted the provisioning packet", ap_ssid)
            else:
                _LOGGER.warning(
                    "Controller %s rejected the provisioning packet with status %s",
                    ap_ssid,
                    ack_status,
                )

        _LOGGER.info(
            "Provisioning finished: %d succeeded, %d failed",
            sum(status == "ok" for status in results.values()),
            sum(status != "ok" for status in results.values()),
        )

        return results

    def queue_config(
        self,
        ssid: str,
        password: str,
        auth_type: int | None = None,
        target_ip: str = _CONTROLLER_AP_TARGET_IP,
    ) -> bool:
        normalized_ssid = ssid.strip()
        if not normalized_ssid:
            return False

        ssid_bytes = normalized_ssid.encode("utf-8", errors="ignore")[:32]
        password_bytes = password.encode("utf-8", errors="ignore")[:64]
        if len(normalized_ssid.encode("utf-8", errors="ignore")) > 32:
            _LOGGER.warning("Target SSID exceeds the 32-byte protocol limit and will be truncated")
        if len(password.encode("utf-8", errors="ignore")) > 64:
            _LOGGER.warning("Target password exceeds the 64-byte protocol limit and will be truncated")
        ssid_field = ssid_bytes + (b"\x00" * (33 - len(ssid_bytes)))
        password_field = password_bytes + (b"\x00" * (65 - len(password_bytes)))

        sanitized_auth = _WIFI_AUTH_WPA2_PSK if password_bytes else _WIFI_AUTH_OPEN
        if auth_type is not None and int(auth_type) == _WIFI_AUTH_OPEN:
            sanitized_auth = _WIFI_AUTH_OPEN

        prefix = struct.pack(
            _PROVISIONING_SET_WIFI_PREFIX_FORMAT,
            PROVISIONING_SET_WIFI,
            _BROADCAST_MAC,
            sanitized_auth,
            ssid_field,
            password_field,
        )
        checksum = _fnv1a32(prefix)
        packet = prefix + struct.pack("<I", checksum)

        try:
            self._commands.put_nowait(_ProvisioningCommand(packet=packet, target_ip=target_ip))
            _LOGGER.info(
                "Queued %d-byte provisioning packet for %s; pending packets=%d",
                len(packet),
                target_ip,
                self._commands.qsize(),
            )
            return True
        except Full:
            _LOGGER.error("Provisioning command queue is full; dropping command")
            return False

    def flush_pending(self, udp_socket, udp_port: int, max_batch: int = 16) -> None:
        for _ in range(max_batch):
            try:
                cmd = self._commands.get_nowait()
            except Empty:
                break
            
            try:
                udp_socket.sendto(cmd.packet, (cmd.target_ip, udp_port))
            except Exception:
                _LOGGER.exception(
                    "Could not send %d-byte provisioning packet to %s:%d; retrying",
                    len(cmd.packet),
                    cmd.target_ip,
                    udp_port,
                )
                try:
                    self._commands.put_nowait(cmd)
                except Full:
                    _LOGGER.exception("Could not requeue failed provisioning packet; queue is full")
                return
            _LOGGER.info(
                "Sent %d-byte provisioning packet to %s:%d",
                len(cmd.packet),
                cmd.target_ip,
                udp_port,
            )

    def handle_packet(self, raw: bytes, addr: tuple[str, int]) -> bool:
        if len(raw) < 1:
            return False

        packet_type = raw[0]
        if packet_type == PROVISIONING_ACK and len(raw) == _PROVISIONING_ACK_SIZE:
            self._handle_ack(raw, addr)
            return True
        if packet_type == PROVISIONING_ACK:
            _LOGGER.warning(
                "Ignoring malformed provisioning acknowledgement from %s:%d: received %d bytes, expected %d",
                addr[0],
                addr[1],
                len(raw),
                _PROVISIONING_ACK_SIZE,
            )
        return False

    def _handle_ack(self, raw: bytes, addr: tuple[str, int]) -> None:
        _, mac, status = struct.unpack(_PROVISIONING_ACK_FORMAT, raw)
        status_name = _PROVISIONING_ACK_STATUS.get(status, f"unknown_{status}")
        with self._ack_lock:
            self._last_ack_time = time.monotonic()
            self._last_ack_status = status_name
        _LOGGER.info(
            "Provisioning acknowledgement from %s:%d for controller %s: %s",
            addr[0],
            addr[1],
            mac.hex(),
            status_name,
        )

    def _get_last_ack_time(self) -> float:
        with self._ack_lock:
            return self._last_ack_time

    def _wait_for_next_ack(self, previous_ack_time: float, timeout_sec: float) -> str | None:
        deadline = time.monotonic() + max(timeout_sec, 0.1)
        while time.monotonic() < deadline:
            with self._ack_lock:
                if self._last_ack_time > previous_ack_time:
                    return self._last_ack_status or "unknown"
            time.sleep(0.05)
        return None