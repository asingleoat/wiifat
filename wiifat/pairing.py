"""Web-driveable Balance Board pairing, mirroring scripts/pair.sh.

The shell script's protocol is a sequence of non-interactive ``bluetoothctl``
invocations: look for an already-known board, otherwise scan while the
operator holds the SYNC button, then pair (failure tolerated on an
already-paired board), trust, connect, and finally wait for the kernel
hid-wiimote driver to expose an input device. A :class:`PairingSession`
replays that sequence on a worker thread with every step published as an
event, so a web page can show the same guidance the script printed.
"""

from __future__ import annotations

import glob
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

BOARD_NAME = "Nintendo RVL-WBC-01"
_DRIVER_BIND_ATTEMPTS = 10


class PairingSession:
    """At most one pairing attempt at a time, driven over HTTP."""

    def __init__(
        self,
        *,
        publish: Callable[[dict[str, object]], None],
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        input_name_glob: str = "/sys/class/input/event*/device/name",
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._publish_cb = publish
        self._runner = runner
        self._popen = popen
        self._input_name_glob = input_name_glob
        self._sleep = sleep
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = "idle"
        self.detail = ""
        self.history: list[dict[str, object]] = []

    # -- lifecycle ---------------------------------------------------------

    def start(self, *, timeout_s: int = 120) -> bool:
        """Begin a pairing attempt; False if one is already in progress."""
        with self._lock:
            if self.state == "running":
                return False
            self.state = "running"
            self.detail = ""
            self.history = []
            self._cancel.clear()
            self._thread = threading.Thread(
                target=self._run,
                args=(timeout_s,),
                name="wiifat-pairing",
                daemon=True,
            )
        self._emit({"event": "pair-state", "state": "running", "detail": ""})
        self._thread.start()
        return True

    def cancel(self) -> bool:
        with self._lock:
            if self.state != "running":
                return False
        self._cancel.set()
        return True

    def snapshot_data(self) -> dict[str, object]:
        with self._lock:
            return {
                "state": self.state,
                "detail": self.detail,
                "history": list(self.history),
            }

    # -- worker ------------------------------------------------------------

    def _run(self, timeout_s: int) -> None:
        try:
            detail = self._pair(timeout_s)
        except _PairingCancelled:
            final = {"event": "pair-state", "state": "cancelled", "detail": ""}
        except _PairingFailed as exc:
            final = {"event": "pair-state", "state": "failed", "detail": str(exc)}
        except Exception as exc:  # defensive: surface unexpected errors
            final = {"event": "pair-state", "state": "failed", "detail": str(exc)}
        else:
            final = {"event": "pair-state", "state": "done", "detail": detail}
        with self._lock:
            self.state = str(final["state"])
            self.detail = str(final["detail"])
        self._emit(final)

    def _pair(self, timeout_s: int) -> str:
        mac = self._find_mac()
        if mac is None:
            self._log(
                f"Scanning up to {timeout_s}s for '{BOARD_NAME}' — press the red "
                "SYNC button inside the battery compartment now. The LEDs blink "
                "for about 20s per press; press again if the scan has not "
                "caught it yet."
            )
            scan = self._popen(
                ["bluetoothctl", "--timeout", str(timeout_s), "scan", "on"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                for _ in range(timeout_s):
                    self._check_cancel()
                    mac = self._find_mac()
                    if mac is not None:
                        break
                    if scan.poll() is not None:
                        break
                    self._sleep(1.0)
            finally:
                try:
                    scan.terminate()
                except OSError:
                    pass
        if mac is None:
            raise _PairingFailed(
                "Timed out without seeing the board. Press SYNC and start again."
            )
        self._log(f"Found board at {mac}")

        # Pairing can report failure on an already-paired board; connect is
        # what counts — same tolerance as scripts/pair.sh.
        self._bluetoothctl("pair", mac, fatal=False)
        self._check_cancel()
        self._bluetoothctl("trust", mac, fatal=False)
        self._check_cancel()
        if not self._bluetoothctl("connect", mac, fatal=False):
            raise _PairingFailed(
                "Connect failed. If the log mentions the connection being "
                "rejected, set ClassicBondedOnly=false in the [General] section "
                "of /etc/bluetooth/input.conf (see the README), then retry."
            )

        self._log("Connected. Waiting for the hid-wiimote driver to bind…")
        for _ in range(_DRIVER_BIND_ATTEMPTS):
            self._check_cancel()
            device = self._find_input_device()
            if device is not None:
                return f"Balance Board is live at {device}."
            self._sleep(1.0)
        raise _PairingFailed(
            "Connected, but no Balance Board input device appeared yet. "
            "Check: cat /sys/class/input/event*/device/name"
        )

    # -- helpers -----------------------------------------------------------

    def _bluetoothctl(self, verb: str, mac: str, *, fatal: bool) -> bool:
        try:
            result = self._runner(
                ["bluetoothctl", verb, mac],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            raise _PairingFailed(f"Could not run bluetoothctl: {exc}") from exc
        for line in (result.stdout or "").splitlines():
            if line.strip():
                self._log(line.strip())
        for line in (result.stderr or "").splitlines():
            if line.strip():
                self._log(line.strip())
        if result.returncode != 0 and fatal:
            raise _PairingFailed(f"bluetoothctl {verb} failed")
        return result.returncode == 0

    def _find_mac(self) -> str | None:
        try:
            result = self._runner(
                ["bluetoothctl", "devices"],
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError as exc:
            raise _PairingFailed(f"Could not run bluetoothctl: {exc}") from exc
        for line in (result.stdout or "").splitlines():
            if BOARD_NAME in line:
                parts = line.split()
                if len(parts) >= 2:
                    return parts[1]
        return None

    def _find_input_device(self) -> str | None:
        for name_path in glob.glob(self._input_name_glob):
            try:
                name = Path(name_path).read_text()
            except OSError:
                continue
            if "Balance Board" in name:
                event_dir = Path(name_path).parent.parent
                return f"/dev/input/{event_dir.name}"
        return None

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise _PairingCancelled()

    def _log(self, text: str) -> None:
        self._emit({"event": "pair-log", "text": text})

    def _emit(self, event: dict[str, object]) -> None:
        with self._lock:
            self.history.append(event)
        self._publish_cb(event)


class _PairingCancelled(Exception):
    pass


class _PairingFailed(Exception):
    pass
