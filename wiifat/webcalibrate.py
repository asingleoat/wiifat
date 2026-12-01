"""Drive the interactive calibration flow from a web client.

The console flow in :mod:`wiifat.calibrate` is already parameterised over
``input_fn`` / ``output_fn`` / ``frame_source``.  A :class:`CalibrationSession`
runs that exact flow on a worker thread and adapts the three channels to the
web: prompts and log lines become published events, answers arrive from HTTP
handlers, and board frames are fed in by the scale daemon through its
calibration gate.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from typing import Callable, Iterator, Mapping

from .calibrate import calibrate_flow


class CalibrationCancelled(Exception):
    """Raised inside the worker thread when the operator cancels."""


PROMPT_CONTINUE = "continue"
PROMPT_NUMBER = "number"
PROMPT_CONFIRM = "confirm"

_CANCEL = object()
_FRAME_PUBLISH_INTERVAL_S = 0.3


def classify_prompt(text: str) -> str:
    """Map a console prompt to the control the web page should show."""
    if "in kg" in text:
        return PROMPT_NUMBER
    if "[y/n]" in text:
        return PROMPT_CONFIRM
    return PROMPT_CONTINUE


class CalibrationSession:
    """At most one calibration wizard run at a time.

    Events are dicts with an ``event`` key (``state``, ``log``, ``prompt``,
    ``frame``) published through the injected callback and retained (except
    frames) for replay to late-joining clients.
    """

    def __init__(
        self,
        *,
        config_path: str | os.PathLike[str] | None = None,
        publish: Callable[[dict[str, object]], None],
        gate: "object | None" = None,
    ) -> None:
        self._config_path = config_path
        self._publish_cb = publish
        self._gate = gate
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._answers: queue.Queue[object] = queue.Queue()
        self._frames: queue.Queue[tuple[float, dict[str, float]]] = queue.Queue(
            maxsize=512
        )
        self._cancel = threading.Event()
        self._prompt_counter = 0
        self._last_frame_publish = 0.0
        self.state = "idle"
        self.detail = ""
        self.history: list[dict[str, object]] = []
        self.pending: dict[str, object] | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self, *, rounds: int = 1, check: bool = False) -> bool:
        """Begin a run; False if one is already in progress."""
        with self._lock:
            if self.state == "running":
                return False
            self.state = "running"
            self.detail = ""
            self.history = []
            self.pending = None
            self._cancel.clear()
            self._drain(self._answers)
            self._drain(self._frames)
            self._thread = threading.Thread(
                target=self._run,
                args=(rounds, check),
                name="wiifat-calibrate",
                daemon=True,
            )
        if self._gate is not None:
            self._gate.activate()
        self._emit({"event": "state", "state": "running", "detail": ""})
        self._thread.start()
        return True

    def cancel(self) -> bool:
        """Request cancellation; False when nothing is running."""
        with self._lock:
            if self.state != "running":
                return False
        self._cancel.set()
        self._answers.put(_CANCEL)
        return True

    def start_monitor(self) -> bool:
        """Reserve the board for a live raw readout without calibrating."""
        with self._lock:
            if self.state in ("running", "monitor"):
                return False
            self.state = "monitor"
            self.detail = ""
            self.history = []
            self.pending = None
        if self._gate is not None:
            self._gate.activate()
        self._emit({"event": "state", "state": "monitor", "detail": ""})
        return True

    def stop_monitor(self) -> bool:
        """Release a live readout back to normal weighing."""
        with self._lock:
            if self.state != "monitor":
                return False
            self.state = "idle"
        if self._gate is not None:
            self._gate.deactivate()
        self._emit({"event": "state", "state": "idle", "detail": ""})
        return True

    def snapshot(self) -> dict[str, object]:
        """State, pending prompt and event history for a joining client."""
        with self._lock:
            return {
                "event": "snapshot",
                "state": self.state,
                "detail": self.detail,
                "pending": self.pending,
                "history": list(self.history),
            }

    # -- channels used by HTTP handlers ------------------------------------

    def answer(self, prompt_id: int, text: str) -> bool:
        """Deliver an answer for the currently pending prompt."""
        with self._lock:
            if (
                self.state != "running"
                or self.pending is None
                or self.pending.get("id") != prompt_id
            ):
                return False
        self._answers.put(text)
        return True

    def feed(self, timestamp: float, corners: Mapping[str, float]) -> None:
        """Accept one raw board frame from the daemon (never blocks)."""
        if self.state not in ("running", "monitor"):
            return
        if self.state == "running":
            frame = (timestamp, dict(corners))
            try:
                self._frames.put_nowait(frame)
            except queue.Full:
                try:
                    self._frames.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._frames.put_nowait(frame)
                except queue.Full:
                    pass
        now = time.monotonic()
        if now - self._last_frame_publish >= _FRAME_PUBLISH_INTERVAL_S:
            self._last_frame_publish = now
            self._publish_cb(
                {
                    "event": "frame",
                    "corners": dict(corners),
                    "total": sum(corners.values()),
                }
            )

    # -- worker-thread internals -------------------------------------------

    def _run(self, rounds: int, check: bool) -> None:
        try:
            calibrate_flow(
                rounds=rounds,
                check=check,
                config_path=self._config_path,
                input_fn=self._input_fn,
                frame_source=self._frame_iter(),
                output_fn=self._output_fn,
            )
        except CalibrationCancelled:
            final = {"event": "state", "state": "cancelled", "detail": ""}
        except Exception as exc:  # surface the flow's own error text
            final = {"event": "state", "state": "failed", "detail": str(exc)}
        else:
            final = {"event": "state", "state": "done", "detail": ""}
        with self._lock:
            self.state = str(final["state"])
            self.detail = str(final["detail"])
            self.pending = None
        if self._gate is not None:
            self._gate.deactivate()
        self._emit(final)

    def _input_fn(self, prompt: str) -> str:
        self._prompt_counter += 1
        event = {
            "event": "prompt",
            "id": self._prompt_counter,
            "text": prompt,
            "kind": classify_prompt(prompt),
        }
        with self._lock:
            self.pending = event
        self._emit(event)
        while True:
            if self._cancel.is_set():
                raise CalibrationCancelled()
            try:
                answer = self._answers.get(timeout=0.5)
            except queue.Empty:
                continue
            break
        with self._lock:
            self.pending = None
        if answer is _CANCEL:
            raise CalibrationCancelled()
        return str(answer)

    def _output_fn(self, line: str) -> None:
        self._emit({"event": "log", "text": line})

    def _frame_iter(self) -> Iterator[tuple[float, dict[str, float]]]:
        while True:
            if self._cancel.is_set():
                raise CalibrationCancelled()
            try:
                yield self._frames.get(timeout=0.5)
            except queue.Empty:
                continue

    def _emit(self, event: dict[str, object]) -> None:
        with self._lock:
            self.history.append(event)
        self._publish_cb(event)

    @staticmethod
    def _drain(target: queue.Queue[object]) -> None:
        while True:
            try:
                target.get_nowait()
            except queue.Empty:
                return
