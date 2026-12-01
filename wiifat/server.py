"""POC Flask dashboard with a background Wii Balance Board scale daemon."""

from __future__ import annotations

import argparse
import json
import math
import queue
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, time as datetime_time, timezone
from typing import Callable
from urllib.parse import urlsplit

from flask import Flask, Response, abort, jsonify, redirect, render_template_string, request, url_for

from . import chart, scale
from .colors import UNASSIGNED_COLOR, color_from_key
from .pairing import PairingSession
from .scale import CalibrationGate
from .webcalibrate import CalibrationSession
from .db import Database, DuplicateUserNameError, User, format_timestamp
from .recognize import RecognitionResult, UserModel, recognize, replay_belief
from .statemachine import Measurement
from .units import POUNDS_PER_KG


@dataclass
class BoardStatus:
    """Small synchronized status snapshot shared with the scale thread."""

    message: str = "Scale daemon not started."
    battery_pct: int | None = None


class EventPublisher:
    """Nonblocking in-process fan-out for the small home-LAN SSE audience."""

    def __init__(self, queue_size: int = 32) -> None:
        if queue_size <= 0:
            raise ValueError("queue_size must be positive")
        self.queue_size = queue_size
        self._lock = threading.Lock()
        self._clients: set[queue.Queue[str]] = set()

    def subscribe(self) -> queue.Queue[str]:
        """Register and return one bounded client queue."""
        client: queue.Queue[str] = queue.Queue(maxsize=self.queue_size)
        with self._lock:
            self._clients.add(client)
        return client

    def unsubscribe(self, client: queue.Queue[str]) -> None:
        """Discard a disconnected client's queue."""
        with self._lock:
            self._clients.discard(client)

    def publish(self, event: str, payload: dict[str, object]) -> None:
        """Publish without blocking, dropping each slow client's oldest event."""
        message = _sse_message(event, payload)
        with self._lock:
            for client in self._clients:
                if client.full():
                    try:
                        client.get_nowait()
                    except queue.Empty:
                        pass
                try:
                    client.put_nowait(message)
                except queue.Full:
                    pass

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)


def _sse_message(event: str, payload: dict[str, object]) -> str:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n"


def _rename_error(message: str, status: int, wants_json: bool) -> Response:
    if wants_json:
        response = jsonify({"ok": False, "error": message})
        response.status_code = status
        return response
    return Response(message, status=status, mimetype="text/plain")


def _requested_chart_window() -> chart.ChartWindow:
    try:
        return chart.chart_window(request.args.get("window"))
    except ValueError as exc:
        abort(400, str(exc))


_STYLE = """
<link rel="stylesheet" href="/static/css/amber-console.css">
<style>
/* App overlay on Amber Console (vendored, BSD-3). Some form markup is
   pinned by tests, so bare button/input/select take the console look here
   instead of carrying ac-btn / ac-input classes. Per-user badge colors are
   the one deliberate break from the monochrome discharge ramp: identity
   stays hued. */
/* Half-strength plasma: scatter is how much light reaches the halo
   (neon = 1.0 by definition), spread is its square root. Micro type is
   doubled from the 8px default — an integer multiple of the Silkscreen
   bitmap grid, so it scales crisp. */
:root { --ac-halo-scatter: 0.5; --ac-halo-spread: 0.71; --ac-type-micro: 18px; color-scheme: dark; }
/* Scrollbars in the console's own language: the track is a recessed
   well, the thumb a dim-tier control that brightens on hover. Firefox
   takes the two-color form; Chromium takes the pseudo-elements. */
html { scrollbar-color: var(--ac-emit-50) var(--ac-screen-well); }
@supports selector(::-webkit-scrollbar) {
  html { scrollbar-color: auto; }
  ::-webkit-scrollbar { width: 14px; height: 14px; }
  ::-webkit-scrollbar-track { background: var(--ac-screen-well); }
  ::-webkit-scrollbar-thumb { background: var(--ac-emit-50); border: 2px solid var(--ac-screen-well); }
  ::-webkit-scrollbar-thumb:hover { background: var(--ac-emit-70); }
  ::-webkit-scrollbar-corner { background: var(--ac-screen-well); }
}
.ac-screen__body { max-width: 1100px; margin: 0 auto; }
[hidden] { display: none !important; }
.console-footer { margin: 32px 0 16px; display: flex; align-items: center; gap: 24px; }
.masthead { display: flex; align-items: baseline; gap: 12px; }
.ac-panel { margin: 24px 0; }
form { margin: 0; }
form.inline { display: inline-block; margin: 2px 4px 2px 0; }
button {
  font-family: var(--ac-font-terminal);
  font-size: var(--ac-type-body);
  line-height: 1;
  text-transform: uppercase;
  letter-spacing: var(--ac-tracking-body);
  color: var(--ac-ink);
  background: transparent;
  border: var(--ac-border-w) solid var(--ac-stroke);
  box-shadow: var(--ac-glow-box);
  text-shadow: var(--ac-glow-text);
  border-radius: var(--ac-radius-sm);
  padding: 4px 10px;
  cursor: pointer;
}
button:hover { color: var(--ac-ink-bright); border-color: var(--ac-ink-bright); }
button.small { font-size: var(--ac-type-micro); padding: 3px 7px; }
input:not([type="hidden"]):not([type="checkbox"]), select {
  box-sizing: border-box;
  font-family: var(--ac-font-terminal);
  font-size: var(--ac-type-body);
  color: var(--ac-ink-bright);
  text-shadow: var(--ac-glow-text);
  background: var(--ac-screen-well);
  border: var(--ac-border-w) solid var(--ac-stroke-dim);
  box-shadow: var(--ac-glow-box-dim);
  border-radius: var(--ac-radius-sm);
  padding: 4px 8px;
  letter-spacing: var(--ac-tracking-body);
  caret-color: var(--ac-ink-bright);
}
.badge {
  display: inline-block;
  font-family: var(--ac-font-micro);
  font-size: var(--ac-type-micro);
  line-height: 1.4;
  letter-spacing: var(--ac-tracking-micro);
  text-transform: uppercase;
  padding: 4px 8px;
  border-radius: 2px;
  color: #fff;
  text-decoration: none;
  text-shadow: none;
}
a.badge:hover { color: #fff; }
.user-heading h1 .badge { font-family: var(--ac-font-terminal); font-size: inherit; letter-spacing: var(--ac-tracking-body); line-height: 1.1; }
.muted { color: var(--ac-ink-dim); text-shadow: none; }
/* Console tables uppercase their cells, which would turn μ/σ into Μ/Σ. */
.ac-table td.model { text-transform: none; }
.live-detail { color: var(--ac-ink); }
.live-detail:empty { display: none; }
img.chart { display: block; width: 100%; }
.user-heading { display: flex; align-items: center; gap: 8px; }
</style>
"""


_PLAIN_STYLE = """
<style>
/* Plain fallback theme: the pre-console look, mapped onto the console
   markup. Served instead of the amber stylesheet when the theme cookie
   opts out, so the ac-* classes get modest equivalents here. */
body { font-family: sans-serif; max-width: 1100px; margin: 2rem auto; padding: 0 1rem; color: #222; }
h1, h2 { margin-bottom: .5rem; }
.masthead { display: flex; align-items: baseline; gap: .6rem; }
.masthead .ac-badge { color: #666; font-size: .85rem; }
.ac-mesh { display: none; }
.ac-panel { border: 1px solid #ddd; border-radius: .3rem; padding: .75rem; margin: 1.25rem 0; }
.ac-panel__title { display: block; font-weight: 600; margin-bottom: .5rem; }
.ac-stack { display: flex; flex-direction: column; gap: .75rem; }
.ac-row { display: flex; flex-wrap: wrap; gap: .5rem; align-items: center; }
.ac-statusbar { padding: .65rem; background: #f2f5f7; border-radius: .3rem; font-size: 1.15rem; font-weight: 600; }
.ac-meter__track { height: .7rem; background: #d8dde1; border-radius: .4rem; overflow: hidden; }
.ac-meter__bar { width: calc(var(--ac-meter-value, 0) * 1%); height: 100%; background: #3d8b5f; transition: width .15s linear; }
.ac-check { display: inline-flex; align-items: center; gap: .3rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; border-bottom: 1px solid #ddd; padding: .45rem; vertical-align: top; }
.badge { display: inline-block; border-radius: .8rem; padding: .15rem .55rem; color: #fff; text-decoration: none; }
form { margin: 0; }
form.inline { display: inline; margin-right: .25rem; }
input, button, select { padding: .3rem .45rem; margin: .15rem; }
button.small { font-size: .8rem; padding: .15rem .35rem; }
.user-heading { display: flex; align-items: center; gap: .4rem; }
.muted { color: #666; }
img.chart { width: 100%; max-width: 900px; }
.console-footer { margin: 2rem 0 1rem; color: #666; font-size: .85rem; display: flex; align-items: center; gap: 1.5rem; }
.console-footer label { display: inline-flex; align-items: center; gap: .4rem; }
[hidden] { display: none !important; }
</style>
"""


_WII_STYLE = """
<style>
/* Wii-inspired theme: the Shop Channel's glossy white-and-sky-blue look
   rebuilt from scratch — colors, gradients and shapes only, no Nintendo
   assets. M PLUS Rounded 1c (OFL, vendored) stands in for the console's
   rounded gothic: the same uniform-stroke skeleton with soft terminals.
   Served when the theme cookie says wii. */
@font-face {
  font-family: "M PLUS Rounded 1c";
  src: url("/static/fonts/MPLUSRounded1c-400-latin.woff2") format("woff2");
  font-weight: 400;
  font-display: swap;
  unicode-range: U+0000-00FF, U+2013-2014, U+2018-201A, U+201C-201E, U+2026, U+2192;
}
@font-face {
  font-family: "M PLUS Rounded 1c";
  src: url("/static/fonts/MPLUSRounded1c-400-latin-ext.woff2") format("woff2");
  font-weight: 400;
  font-display: swap;
  unicode-range: U+0100-02BA, U+1E00-1EFF, U+2113;
}
@font-face {
  font-family: "M PLUS Rounded 1c";
  src: url("/static/fonts/MPLUSRounded1c-700-latin.woff2") format("woff2");
  font-weight: 700;
  font-display: swap;
  unicode-range: U+0000-00FF, U+2013-2014, U+2018-201A, U+201C-201E, U+2026, U+2192;
}
@font-face {
  font-family: "M PLUS Rounded 1c";
  src: url("/static/fonts/MPLUSRounded1c-700-latin-ext.woff2") format("woff2");
  font-weight: 700;
  font-display: swap;
  unicode-range: U+0100-02BA, U+1E00-1EFF, U+2113;
}
@font-face {
  font-family: "M PLUS Rounded 1c";
  src: url("/static/fonts/MPLUSRounded1c-800-latin.woff2") format("woff2");
  font-weight: 800;
  font-display: swap;
  unicode-range: U+0000-00FF, U+2013-2014, U+2018-201A, U+201C-201E, U+2026, U+2192;
}
@font-face {
  font-family: "M PLUS Rounded 1c";
  src: url("/static/fonts/MPLUSRounded1c-800-latin-ext.woff2") format("woff2");
  font-weight: 800;
  font-display: swap;
  unicode-range: U+0100-02BA, U+1E00-1EFF, U+2113;
}
:root { color-scheme: light; }
[hidden] { display: none !important; }
body {
  font-family: "M PLUS Rounded 1c", "Segoe UI", sans-serif;
  /* The menu's pale grey glass with its faint horizontal scan texture. */
  background:
    repeating-linear-gradient(180deg, rgba(255, 255, 255, .5) 0 1px, transparent 1px 4px),
    linear-gradient(#f2f6f8, #e2e9ed) fixed;
  color: #39454c;
  max-width: 1100px;
  margin: 2rem auto;
  padding: 0 1rem;
}
html { scrollbar-color: #c3ced5 transparent; }
@supports selector(::-webkit-scrollbar) {
  html { scrollbar-color: auto; }
  ::-webkit-scrollbar { width: 14px; height: 14px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: #c3ced5; border-radius: 999px; border: 3px solid #eef2f5; }
  ::-webkit-scrollbar-thumb:hover { background: #9fb4bf; }
}
.ac-mesh { display: none; }
/* The console wordmark grey, not the shop blue. */
.masthead h1 { color: #8f979c; font-weight: 800; font-size: 2.5rem; margin: 0 0 .5rem; letter-spacing: -.5px; }
.ac-panel {
  background: #fff;
  border: 2px solid #dde3e7;
  border-radius: 18px;
  padding: 16px 20px;
  margin: 18px 0;
  box-shadow: 0 2px 6px rgba(90, 110, 120, .08), inset 0 1px 0 #fff;
}
.ac-panel__title { display: block; font-weight: 800; color: #00a0d8; margin-bottom: 8px; font-size: 1.05rem; }
.ac-stack { display: flex; flex-direction: column; gap: 12px; }
.ac-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.ac-statusbar {
  font-weight: 800;
  font-size: 1.15rem;
  color: #fff;
  text-shadow: 0 1px 1px rgba(0, 60, 90, .35);
  background: linear-gradient(#5fc9f0, #16a3dc 55%, #0d8ec4);
  border-radius: 999px;
  padding: 10px 22px;
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .5), 0 1px 3px rgba(50, 90, 110, .25);
}
.ac-meter__track { height: 14px; background: #dfe7ec; border-radius: 999px; overflow: hidden; box-shadow: inset 0 1px 2px rgba(60, 80, 90, .2); }
.ac-meter__bar { width: calc(var(--ac-meter-value, 0) * 1%); height: 100%; background: linear-gradient(#6fd0f4, #13a0d8); border-radius: 999px; transition: width .15s linear; }
.ac-check { display: inline-flex; align-items: center; gap: 6px; }
table { border-collapse: collapse; width: 100%; font-size: 1rem; }
th { background: #f2f6f8; color: #5d6b74; }
/* Dotted separators, the way the console's settings screens ruled rows. */
th, td { text-align: left; padding: 9px 10px; border-bottom: 1px dotted #c9d3d9; vertical-align: top; }
tr:last-child td { border-bottom: none; }
tbody tr:hover td, table tr:hover td { background: #f3fafd; }
.badge {
  display: inline-block;
  border-radius: 999px;
  padding: 3px 12px;
  font-weight: 700;
  color: #fff;
  text-shadow: 0 1px 1px rgba(0, 0, 0, .2);
  text-decoration: none;
  background-image: linear-gradient(rgba(255, 255, 255, .3), rgba(255, 255, 255, 0) 55%);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, .4), 0 1px 1px rgba(60, 80, 90, .2);
}
form { margin: 0; }
form.inline { display: inline-block; margin: 2px 4px 2px 0; }
button {
  font-family: inherit;
  font-weight: 800;
  font-size: .95rem;
  color: #0b87b8;
  background: linear-gradient(#ffffff, #eef2f4 45%, #dfe6ea);
  border: 1px solid #b9c6cd;
  border-radius: 999px;
  padding: 6px 18px;
  box-shadow: 0 1px 2px rgba(60, 80, 90, .15), inset 0 1px 0 #fff;
  cursor: pointer;
  transition: transform .12s ease, box-shadow .12s ease, background .12s ease;
}
/* The pointer-hover pop: a light lift and the selection glow. */
button:hover {
  background: linear-gradient(#ffffff, #e6f6fd 45%, #cdeefb);
  border-color: #7fcbe9;
  transform: scale(1.04);
  box-shadow: 0 0 0 3px rgba(60, 180, 230, .3), 0 2px 5px rgba(60, 80, 90, .2), inset 0 1px 0 #fff;
}
button:active { transform: scale(.97); }
button.small { font-size: .85rem; padding: 3px 12px; }
input:not([type="hidden"]):not([type="checkbox"]), select {
  font-family: inherit;
  font-size: 1rem;
  color: #39454c;
  background: #fff;
  border: 1px solid #c2ccd3;
  border-radius: 10px;
  padding: 6px 10px;
}
input:focus, select:focus { outline: 3px solid rgba(60, 180, 230, .35); outline-offset: 0; border-color: #7fcbe9; }
a { color: #0b87b8; font-weight: 700; text-decoration: none; }
a:hover { text-decoration: underline; }
a.badge:hover { text-decoration: none; }
.muted { color: #8b979e; }
.live-detail:empty { display: none; }
img.chart { display: block; width: 100%; border-radius: 10px; }
.user-heading { display: flex; align-items: center; gap: 8px; }
.user-heading h1 { margin: 0; }
/* The bottom bar: a rounded glass band like the menu's lower rail. */
.console-footer {
  margin: 2rem 0 1rem;
  color: #7b8a93;
  font-size: .95rem;
  background: linear-gradient(#ffffff, #eef2f4 50%, #e0e7eb);
  border: 2px solid #dde3e7;
  border-radius: 999px;
  padding: 10px 22px;
  box-shadow: inset 0 1px 0 #fff, 0 2px 5px rgba(90, 110, 120, .1);
  display: flex;
  justify-content: center;
  align-items: center;
  gap: 24px;
}
</style>
"""


_FOOTER = """
<footer class="console-footer">
  <a href="{{ url_for('calibrate_page') }}">Board setup</a>
  <form method="post" action="{{ url_for('set_theme_route') }}">
    <label>Theme <span class="ac-select"><select class="ac-input" name="theme" onchange="this.form.submit()">
      <option value="amber"{% if theme == 'amber' %} selected{% endif %}>Amber console</option>
      <option value="wii"{% if theme == 'wii' %} selected{% endif %}>Wii</option>
      <option value="plain"{% if theme == 'plain' %} selected{% endif %}>Plain</option>
    </select></span></label>
    <noscript><button type="submit">Apply</button></noscript>
  </form>
</footer>
"""


_CALIBRATE_PAGE = """
<!doctype html><title>Board setup — WiiFat</title>{{ style|safe }}
<body>
<div class="ac-screen ac-bloom">
<span class="ac-mesh"></span>
<main class="ac-screen__body">
<p><a href="{{ url_for('dashboard') }}">← Dashboard</a></p>
<header class="masthead"><h1>Board setup</h1></header>
<div id="conn-note" class="muted" hidden>Connection to the server lost — retrying…</div>

<div class="ac-panel">
  <span class="ac-panel__title">Pairing</span>
  <div class="ac-stack">
    <p>Pairs (or re-connects) the board over Bluetooth. Open the battery
    compartment first — you will press the red SYNC button when scanning
    starts, and again if the first blink window passes without a match.</p>
    <div class="ac-row ac-row--wrap" style="--ac-gap: 10px">
      <button id="pair-start" type="button">Start pairing</button>
      <button id="pair-cancel" type="button" hidden>Cancel pairing</button>
    </div>
    <div id="pair-state" aria-live="polite"></div>
    <div id="pair-log" class="muted" style="max-height: 200px; overflow-y: auto; white-space: pre-wrap;"></div>
  </div>
</div>

<div class="ac-panel">
  <span class="ac-panel__title">Live readout</span>
  <div class="ac-stack">
    <p>Sanity-check the cells: the readout reports uncalibrated raw values
    straight from the board, so expect a known weight to land only in the
    right neighborhood. Weighing pauses while the readout is on.</p>
    <div class="ac-row ac-row--wrap" style="--ac-gap: 10px">
      <button id="mon-start" type="button">Start readout</button>
      <button id="mon-stop" type="button" hidden>Stop readout</button>
    </div>
    <div id="mon-cells" class="muted">—</div>
  </div>
</div>

<div class="ac-panel">
  <span class="ac-panel__title">Calibration</span>
  <div class="ac-stack">
    <p>You need one precisely known mass (anything a kitchen scale can verify
    — sub-kilogram works) and two heavy unweighed objects, such as full water
    jugs, each of which is heavy enough to pull all four corner measurements
    positive when the weight is placed in the center of the board. The guided flow takes
    about ten minutes; weighing pauses while it runs. The reasoning behind the
    procedure is in docs/calibration.md.</p>
    <form id="cal-start" class="ac-row ac-row--wrap" style="--ac-gap: 10px">
      <label>Rounds <span class="ac-select"><select class="ac-input" name="rounds">
        <option value="1" selected>1</option>
        <option value="2">2</option>
        <option value="3">3</option>
      </select></span></label>
      <label class="ac-check"><input type="checkbox" name="check" checked><span>Standing check afterwards</span></label>
      <button type="submit">Start calibration</button>
    </form>
  </div>
</div>

<div id="cal-run" class="ac-panel" hidden>
  <div class="ac-stack">
    <div id="cal-state" class="ac-statusbar" role="status">Idle.</div>
    <div id="cal-cells" class="muted">Live cell readout appears once the board is connected.</div>
    <div id="cal-prompt-text" aria-live="polite"></div>
    <div id="cal-controls" class="ac-row ac-row--wrap" style="--ac-gap: 10px" hidden>
      <input id="cal-answer" class="ac-input" type="number" step="any" min="0" placeholder="kg" hidden>
      <button id="cal-continue" type="button">Continue</button>
      <button id="cal-yes" type="button" hidden>Save</button>
      <button id="cal-no" type="button" hidden>Discard</button>
    </div>
    <div id="cal-log" class="muted" style="max-height: 320px; overflow-y: auto; white-space: pre-wrap;"></div>
    <div class="ac-row"><button id="cal-cancel" type="button" hidden>Cancel calibration</button></div>
  </div>
</div>
</main>
</div>
</body>
<script>
(() => {
  const byId = (name) => document.getElementById(name);
  const startForm = byId("cal-start");
  const startButton = startForm.querySelector("button");
  const runPanel = byId("cal-run");
  const stateBar = byId("cal-state");
  const cells = byId("cal-cells");
  const promptText = byId("cal-prompt-text");
  const controls = byId("cal-controls");
  const answerInput = byId("cal-answer");
  const continueButton = byId("cal-continue");
  const yesButton = byId("cal-yes");
  const noButton = byId("cal-no");
  const log = byId("cal-log");
  const cancelButton = byId("cal-cancel");
  const pairStart = byId("pair-start");
  const pairCancel = byId("pair-cancel");
  const pairState = byId("pair-state");
  const pairLog = byId("pair-log");
  const monStart = byId("mon-start");
  const monStop = byId("mon-stop");
  const monCells = byId("mon-cells");
  let pending = null;

  function post(url, data) {
    return fetch(url, {
      method: "POST",
      headers: {"Content-Type": "application/x-www-form-urlencoded"},
      body: new URLSearchParams(data || {}),
    }).then((response) => {
      if (!response.ok && response.status !== 409) {
        appendLog(`Request failed (HTTP ${response.status}).`);
      }
      return response;
    }).catch(() => {
      appendLog("Request failed — could not reach the server.");
      return {ok: false, status: 0};
    });
  }

  function appendLog(text) {
    log.append(document.createTextNode(text + "\\n"));
    log.scrollTop = log.scrollHeight;
  }

  function showPrompt(prompt) {
    pending = prompt;
    if (!prompt) {
      promptText.textContent = "";
      controls.hidden = true;
      return;
    }
    promptText.textContent = prompt.text;
    controls.hidden = false;
    answerInput.hidden = prompt.kind !== "number";
    continueButton.hidden = prompt.kind === "confirm";
    continueButton.textContent = prompt.kind === "number" ? "Submit" : "Continue";
    yesButton.hidden = prompt.kind !== "confirm";
    noButton.hidden = prompt.kind !== "confirm";
    if (prompt.kind === "number") answerInput.focus();
  }

  function setState(state, detail) {
    const labels = {
      idle: "Ready.",
      monitor: "Live readout running — weighing paused.",
      running: "Calibration running.",
      done: "Calibration complete.",
      failed: "Calibration failed: ",
      cancelled: "Calibration cancelled.",
    };
    stateBar.textContent = (labels[state] || state) + (detail || "");
    runPanel.hidden = state === "idle" || state === "monitor";
    cancelButton.hidden = state !== "running";
    startButton.disabled = state === "running";
    monStart.disabled = state === "running" || state === "monitor";
    monStop.hidden = state !== "monitor";
    if (state !== "running") showPrompt(null);
  }

  function setPairState(state, detail) {
    const labels = {
      idle: "",
      running: "Pairing…",
      done: "",
      failed: "Pairing failed: ",
      cancelled: "Pairing cancelled.",
    };
    pairState.textContent = (labels[state] ?? state) + (detail || "");
    pairStart.disabled = state === "running";
    pairCancel.hidden = state !== "running";
  }

  function sendAnswer(text) {
    if (!pending) return;
    const current = pending;
    controls.querySelectorAll("button, input").forEach((el) => { el.disabled = true; });
    post("{{ url_for('calibrate_answer_route') }}", {prompt_id: current.id, text: text})
      .then((response) => {
        controls.querySelectorAll("button, input").forEach((el) => { el.disabled = false; });
        // Hide the prompt only once the flow actually took the answer; a
        // refused or failed send leaves it on screen to try again.
        if (response.ok && pending === current) showPrompt(null);
      });
  }

  continueButton.addEventListener("click", () => {
    sendAnswer(pending && pending.kind === "number" ? answerInput.value : "");
  });
  answerInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      sendAnswer(answerInput.value);
    }
  });
  yesButton.addEventListener("click", () => sendAnswer("y"));
  noButton.addEventListener("click", () => sendAnswer("n"));
  cancelButton.addEventListener("click", () => {
    post("{{ url_for('calibrate_cancel_route') }}");
  });
  pairStart.addEventListener("click", () => {
    post("{{ url_for('pair_start_route') }}");
  });
  pairCancel.addEventListener("click", () => {
    post("{{ url_for('pair_cancel_route') }}");
  });
  monStart.addEventListener("click", () => {
    monCells.textContent =
      "Waiting for frames — if the board's light is off, press its power button.";
    post("{{ url_for('monitor_start_route') }}");
  });
  monStop.addEventListener("click", () => {
    post("{{ url_for('monitor_stop_route') }}");
  });
  startForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const data = new FormData(startForm);
    post("{{ url_for('calibrate_start_route') }}", {
      rounds: data.get("rounds"),
      check: data.get("check") ? "1" : "",
    });
  });

  function handle(data) {
    if (data.event === "snapshot") {
      log.replaceChildren();
      pairLog.replaceChildren();
      (data.history || []).forEach(handle);
      setState(data.state, data.detail);
      showPrompt(data.pending || null);
      if (data.pairing) {
        (data.pairing.history || []).forEach(handle);
        setPairState(data.pairing.state, data.pairing.detail);
      }
      return;
    }
    if (data.event === "log") {
      appendLog(data.text);
    } else if (data.event === "prompt") {
      appendLog("> " + data.text);
      showPrompt(data);
    } else if (data.event === "state") {
      setState(data.state, data.detail);
    } else if (data.event === "pair-log") {
      pairLog.append(document.createTextNode(data.text + "\\n"));
      pairLog.scrollTop = pairLog.scrollHeight;
    } else if (data.event === "pair-state") {
      setPairState(data.state, data.detail);
    } else if (data.event === "frame") {
      const line = Object.entries(data.corners)
        .map(([name, value]) => `${name} ${value.toFixed(2)}`)
        .join("   ") + `   total ${data.total.toFixed(2)} kg (raw)`;
      cells.textContent = line;
      monCells.textContent = line;
    }
  }

  const connNote = byId("conn-note");
  const events = new EventSource("{{ url_for('calibrate_events') }}");
  events.onerror = () => { connNote.hidden = false; };
  ["snapshot", "log", "prompt", "state", "pair-log", "pair-state", "frame"].forEach((name) => {
    events.addEventListener(name, (event) => {
      connNote.hidden = true;
      try { handle(JSON.parse(event.data)); } catch (_error) {}
    });
  });
})();
</script>
"""


_DASHBOARD = """
<!doctype html><title>WiiFat</title>{{ style|safe }}
<body>
<!-- The frame lives on a wrapper, not on body: ac-screen is overflow:clip,
     which the viewport would inherit from body and stop the page scrolling.
     The framework's docs pages use this same structure. -->
<div class="ac-screen ac-bloom">
<span class="ac-mesh"></span>
<main class="ac-screen__body">
<header class="masthead"><h1>WiiFat</h1></header>
<div id="live-panel" class="ac-panel">
  <div class="ac-stack">
    <div id="live-message" class="ac-statusbar" role="status">{{ status.message }}</div>
    <div id="live-detail" class="live-detail"></div>
    <div id="live-progress" class="ac-meter" hidden>
      <div id="live-progress-track" class="ac-meter__track" style="--ac-meter-value: 0" role="progressbar"
           aria-valuenow="0" aria-valuemin="0" aria-valuemax="100" aria-label="Measurement progress">
        <div id="live-progress-fill" class="ac-meter__bar"></div>
      </div>
    </div>
    <div id="live-battery" class="muted">{% if status.battery_pct is not none %}Battery {{ status.battery_pct }}%{% endif %}</div>
  </div>
</div>

<div class="ac-panel ac-panel--dim">
  <div class="ac-stack">
    <form class="chart-window" method="get" action="{{ url_for('dashboard') }}">
      <label>Show <span class="ac-select"><select class="ac-input" name="window" onchange="this.form.submit()">
        {% for option in windows %}<option value="{{ option.key }}"{% if option.key == window.key %} selected{% endif %}>{{ option.label }}</option>{% endfor %}
      </select></span></label>
      <noscript><button type="submit">Show</button></noscript>
    </form>
    <img class="chart" src="{{ url_for('chart_all', window=window.key) }}" alt="Weight chart">
  </div>
</div>

<div class="ac-panel">
  <div class="ac-stack">
    <form method="post" action="{{ url_for('create_user_route') }}" class="ac-row ac-row--wrap" style="--ac-gap: 8px">
      <input name="name" required placeholder="Name">
      <input name="seed_weight" type="number" min="0.01" step="0.01" placeholder="Optional seed kg">
      <button type="submit">Create user</button>
    </form>
    <div class="ac-table-scroll"><table class="ac-table"><tr><th>User</th><th>Latest</th><th>Assigned count</th><th>Model</th></tr>
{% for summary in summaries %}<tr>
  <td><a class="badge" style="background: {{ summary.user.color }}" href="{{ url_for('user_page', user_id=summary.user.id) }}">{{ summary.user.name }}</a>
    <form class="inline" method="post" action="{{ url_for('reroll_user_color_route', user_id=summary.user.id) }}"><button class="small" type="submit">reroll color</button></form></td>
  <td>{{ summary.latest.weight_kg|weight if summary.latest else '—' }}</td>
  <td>{{ summary.count }}</td>
  <td class="model">{% if summary.user.mu_kg is not none %}μ {{ summary.user.mu_kg|weight }},
      σ {{ summary.user.sigma_kg|weight }}{% else %}unseeded{% endif %}</td>
</tr>{% else %}<tr><td colspan="4">No users yet.</td></tr>{% endfor %}</table></div>
  </div>
</div>

<div class="ac-panel">
  <span class="ac-panel__title">Unclaimed</span>
  <div class="ac-table-scroll"><table class="ac-table"><tr><th>Time</th><th>Weight</th><th>Claim</th></tr>
{% for item in unclaimed %}<tr><td>{{ item.timestamp|timestamp }}</td><td>{{ item.weight_kg|weight }}</td><td>
  {% for user in users %}<form class="inline" method="post" action="{{ url_for('assign_route') }}">
    <input type="hidden" name="measurement_id" value="{{ item.id }}">
    <input type="hidden" name="user_id" value="{{ user.id }}">
    <button type="submit">{{ user.name }}</button>
  </form>{% endfor %}
  <form class="inline" method="post" action="{{ url_for('create_user_route') }}">
    <input type="hidden" name="measurement_id" value="{{ item.id }}">
    <input name="name" required size="10" placeholder="New name">
    <button type="submit">Create &amp; claim</button>
  </form>
  <form class="inline" method="post" action="{{ url_for('delete_measurement_route', measurement_id=item.id) }}">
    <button type="submit">Delete</button>
  </form>
</td></tr>{% else %}<tr><td colspan="3">Nothing waiting for a claim.</td></tr>{% endfor %}</table></div>
</div>

<div class="ac-panel">
  <span class="ac-panel__title">Latest weigh-ins</span>
  <div class="ac-table-scroll"><table class="ac-table"><tr><th>Time</th><th>Weight</th><th>User</th><th>Assignment</th></tr>
{% for item in latest %}<tr><td>{{ item.timestamp|timestamp }}</td><td>{{ item.weight_kg|weight }}</td>
<td>{% if item.user_id %}<span class="badge" style="background: {{ users_by_id[item.user_id].color }}">{{ users_by_id[item.user_id].name }}</span>{% else %}<span class="badge" style="background: {{ unassigned_color }}">unclaimed</span>{% endif %}</td>
<td>{{ item.assign_method or '—' }}{% if item.assign_confidence is not none %} {{ '%.1f%%'|format(100 * item.assign_confidence) }}{% endif %}
{% if item.user_id %}<form class="inline" method="post" action="{{ url_for('unassign_route') }}"><input type="hidden" name="measurement_id" value="{{ item.id }}"><button type="submit">Unassign</button></form>{% endif %}</td>
</tr>{% else %}<tr><td colspan="4">No measurements yet.</td></tr>{% endfor %}</table></div>
</div>
""" + _FOOTER + """
</main>
</div>
</body>
<script>
(() => {
  const message = document.getElementById("live-message");
  const detail = document.getElementById("live-detail");
  const progress = document.getElementById("live-progress");
  const progressTrack = document.getElementById("live-progress-track");
  const battery = document.getElementById("live-battery");
  const unassignedColor = "{{ unassigned_color }}";
  let showingResult = false;

  function payload(event) {
    try { return JSON.parse(event.data); } catch (_error) { return {}; }
  }

  function showBattery(value) {
    if (value !== null && value !== undefined) battery.textContent = `Battery ${value}%`;
  }

  function setText(value) {
    message.replaceChildren(document.createTextNode(value));
  }

  const events = new EventSource("{{ url_for('events') }}");
  events.addEventListener("status", (event) => {
    const data = payload(event);
    showBattery(data.battery_pct);
    if (showingResult) return;
    const raw = String(data.message || "");
    if (/waiting|disconnected|powered off|stopped/i.test(raw)) {
      setText("Board off — press its power button");
    } else if (raw) {
      setText(raw);
    }
  });

  events.addEventListener("progress", (event) => {
    const data = payload(event);
    if (showingResult) return;
    const fill = Math.max(0, Math.min(1, Number(data.fill) || 0));
    const pct = Math.round(100 * fill);
    progressTrack.style.setProperty("--ac-meter-value", String(pct));
    progressTrack.setAttribute("aria-valuenow", String(pct));
    if (data.state === "IDLE") {
      setText("Ready — step on to weigh.");
      detail.textContent = "";
      progress.hidden = true;
    } else if (data.state === "MEASURING") {
      setText("Measuring — hold still…");
      const total = Number(data.total_kg);
      const stdev = data.stdev_kg === null ? null : Number(data.stdev_kg);
      detail.textContent = Number.isFinite(total) ? `${total.toFixed(1)} kg` : "";
      if (Number.isFinite(stdev) && stdev >= 0.2) detail.textContent += " — settling…";
      progress.hidden = false;
    } else if (data.state === "MEASURED") {
      setText("Measurement complete…");
      progressTrack.style.setProperty("--ac-meter-value", "100");
      progressTrack.setAttribute("aria-valuenow", "100");
    }
  });

  events.addEventListener("measurement", (event) => {
    const data = payload(event);
    showingResult = true;
    progress.hidden = true;
    detail.textContent = "";
    const kg = Number(data.weight_kg);
    const pounds = kg * {{ pounds_per_kg }};
    setText(`${kg.toFixed(2)} kg / ${pounds.toFixed(1)} lb`);
    const resultNote = document.createElement("span");
    if (data.user) {
      resultNote.className = "badge";
      resultNote.style.background = data.user.color;
      resultNote.textContent = data.user.name;
    } else if (data.assigned) {
      resultNote.className = "muted";
      resultNote.textContent = "recorded";
    } else {
      resultNote.className = "badge";
      resultNote.style.background = unassignedColor;
      resultNote.textContent = "unclaimed";
    }
    message.append(document.createTextNode(" "), resultNote);
    showBattery(data.battery_pct);
    window.setTimeout(() => window.location.reload(), 1500);
  });

  events.onerror = () => {
    if (!showingResult) setText("Live updates reconnecting…");
  };
})();
</script>
"""


_USER_PAGE = """
<!doctype html><title>{{ user.name }} — WiiFat</title>{{ style|safe }}{{ rename_style|safe }}
<body>
<div class="ac-screen ac-bloom">
<span class="ac-mesh"></span>
<main class="ac-screen__body">
<p><a href="{{ url_for('dashboard') }}">← Dashboard</a></p>
<div class="user-heading"><h1><span class="badge editable-user-name" style="background: {{ user.color }}" data-user-name="{{ user.name }}" data-rename-url="{{ url_for('rename_user_route', user_id=user.id) }}" title="Double-click to edit display name">{{ user.name }}</span><span class="rename-error" aria-live="polite"></span></h1>
<form class="inline" method="post" action="{{ url_for('reroll_user_color_route', user_id=user.id) }}"><button class="small" type="submit">reroll color</button></form></div>
<form class="rename-fallback" method="post" action="{{ url_for('rename_user_route', user_id=user.id) }}">
  <label>Display name <input name="name" required value="{{ user.name }}"></label><button type="submit">Rename</button>
</form>
<form id="hidden-user-form" method="post" action="{{ url_for('set_user_hidden_route', user_id=user.id) }}" class="ac-row ac-row--center" style="--ac-gap: 10px">
  <label class="ac-check"><input id="hidden-user-toggle" type="checkbox" name="hidden" value="1"{% if user.hidden %} checked{% endif %}><span>Hide from dashboard</span></label>
  <noscript><button type="submit">Save</button></noscript>
</form>
<p>{{ history|length }} assigned measurements. Model:
{% if user.mu_kg is not none %}μ {{ user.mu_kg|weight }},
σ {{ user.sigma_kg|weight }}{% else %}unseeded{% endif %}.</p>
<div class="ac-panel ac-panel--dim">
  <div class="ac-stack">
    <form class="chart-window" method="get" action="{{ url_for('user_page', user_id=user.id) }}">
      <label>Show <span class="ac-select"><select class="ac-input" name="window" onchange="this.form.submit()">
        {% for option in windows %}<option value="{{ option.key }}"{% if option.key == window.key %} selected{% endif %}>{{ option.label }}</option>{% endfor %}
      </select></span></label>
      <noscript><button type="submit">Show</button></noscript>
    </form>
    <img class="chart" src="{{ url_for('chart_user', user_id=user.id, window=window.key) }}" alt="{{ user.name }} chart">
  </div>
</div>

<div class="ac-panel">
  <span class="ac-panel__title">Add historical entry</span>
  <form method="post" action="{{ url_for('add_manual_measurement_route', user_id=user.id) }}" class="ac-row ac-row--wrap ac-row--center" style="--ac-gap: 10px">
    <label>Weight <input name="weight" type="number" min="0.01" step="0.01" required></label>
    <label>Unit <span class="ac-select"><select class="ac-input" name="unit"><option value="kg">kg</option><option value="lb">lb</option></select></span></label>
    <label>Date <input name="date" type="date" required></label>
    <label>Time <input name="time" type="time"></label>
    <button type="submit">Add entry</button>
  </form>
</div>

<div class="ac-panel">
  <div class="ac-table-scroll"><table class="ac-table"><tr><th>Time</th><th>Weight</th><th>Method</th><th></th></tr>
{% for item in history %}<tr><td>{{ item.timestamp|timestamp }}</td><td>{{ item.weight_kg|weight }}</td>
<td>{{ item.assign_method or '—' }}</td><td>{% if item.source == 'manual' %}<form class="inline" method="post" action="{{ url_for('delete_measurement_route', measurement_id=item.id) }}"><button type="submit">Delete</button></form>{% else %}<form method="post" action="{{ url_for('unassign_route') }}"><input type="hidden" name="measurement_id" value="{{ item.id }}"><button>Unassign</button></form>{% endif %}</td></tr>
{% endfor %}</table></div>
</div>
""" + _FOOTER + """
</main>
</div>
</body>
{{ rename_script|safe }}
<script>
document.getElementById("hidden-user-toggle").addEventListener("change", (event) => {
  event.target.form.submit();
});
</script>
"""


_USER_RENAME_STYLE = """
<style>
.badge input.rename-input { width: auto; margin: 0; padding: 0; border: 0; outline: 1px solid #fff; background: transparent; color: #fff; font: inherit; letter-spacing: inherit; text-transform: inherit; box-shadow: none; text-shadow: none; border-radius: 0; }
/* The var() fallbacks keep this one rule valid under both themes. */
.rename-error { margin-left: 6px; color: var(--ac-ink-bright, #b42318); font-family: var(--ac-font-micro, inherit); font-size: var(--ac-type-micro, .8rem); letter-spacing: var(--ac-tracking-micro, normal); }
</style>
"""


_RENAME_SCRIPT = """
<script>
document.querySelectorAll(".editable-user-name").forEach((badge) => {
  let editing = false;

  function errorNode() {
    return badge.parentElement.querySelector(".rename-error");
  }

  function beginEdit() {
    if (editing) return;
    editing = true;
    const originalName = badge.dataset.userName;
    const error = errorNode();
    if (error) error.textContent = "";
    const input = document.createElement("input");
    input.className = "rename-input";
    input.value = originalName;
    input.size = Math.max(4, originalName.length + 1);
    badge.replaceChildren(input);
    input.focus();
    input.select();
    let settled = false;

    function restore(name) {
      badge.replaceChildren(document.createTextNode(name));
      editing = false;
    }

    async function commit() {
      if (settled) return;
      settled = true;
      input.disabled = true;
      try {
        const response = await fetch(badge.dataset.renameUrl, {
          method: "POST",
          headers: {"Accept": "application/json", "Content-Type": "application/json"},
          body: JSON.stringify({name: input.value})
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Could not rename user.");
        badge.dataset.userName = result.name;
        restore(result.name);
      } catch (failure) {
        restore(originalName);
        if (error) error.textContent = failure.message || "Could not rename user.";
      }
    }

    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        commit();
      } else if (event.key === "Escape") {
        event.preventDefault();
        settled = true;
        restore(originalName);
      }
    });
    input.addEventListener("blur", commit);
  }

  badge.addEventListener("dblclick", (event) => {
    event.preventDefault();
    beginEdit();
  });
});
</script>
"""


def create_app(
    db_path: str | None = None,
    *,
    initial_status: str = "Scale daemon not started.",
    time_fn: Callable[[], float] = time.time,
    config_path: str | None = None,
) -> Flask:
    """Create the web app without starting hardware, suitable for test clients."""
    app = Flask(__name__)
    database = Database(db_path)
    status = BoardStatus(initial_status)
    status_lock = threading.Lock()
    progress_lock = threading.Lock()
    publisher = EventPublisher()
    last_progress_t: float | None = None
    last_progress_state: str | None = None

    def status_payload() -> dict[str, object]:
        with status_lock:
            return {
                "message": status.message,
                "battery_pct": status.battery_pct,
            }

    def set_status(message: str) -> None:
        with status_lock:
            status.message = message
        publisher.publish("status", status_payload())

    def progress_callback(
        timestamp: float,
        snapshot: dict[str, str | float | None],
        total_kg: float,
    ) -> None:
        nonlocal last_progress_t, last_progress_state
        state = str(snapshot["state"])
        with progress_lock:
            state_changed = state != last_progress_state
            due = (
                last_progress_t is None
                or timestamp < last_progress_t
                or timestamp - last_progress_t >= 0.25
            )
            if not state_changed and not due:
                return
            last_progress_t = timestamp
            last_progress_state = state
        stdev_kg = snapshot.get("stdev_kg")
        publisher.publish(
            "progress",
            {
                "state": state,
                "total_kg": float(total_kg),
                "fill": float(snapshot.get("fill") or 0.0),
                "stdev_kg": float(stdev_kg) if stdev_kg is not None else None,
            },
        )

    def measurement_callback(
        measurement_id: int, measurement: Measurement
    ) -> RecognitionResult:
        users = database.list_users()
        result = recognize(
            measurement.weight_kg,
            measurement.timestamp,
            [_user_model(user) for user in users],
        )
        assigned_user = None
        if result.assigned_user_id is not None:
            database.assign_measurement(
                measurement_id,
                result.assigned_user_id,
                method="auto",
                confidence=result.confidence,
            )
            assigned_user = _rebuild_stored_belief(
                database, result.assigned_user_id
            )
        with status_lock:
            status.battery_pct = measurement.battery_pct
        publisher.publish("status", status_payload())
        visible_assignee = (
            assigned_user
            if assigned_user is not None and not assigned_user.hidden
            else None
        )
        was_assigned = result.assigned_user_id is not None
        publisher.publish(
            "measurement",
            {
                "id": measurement_id,
                "ts": format_timestamp(measurement.timestamp),
                "weight_kg": measurement.weight_kg,
                "battery_pct": measurement.battery_pct,
                "user": (
                    {
                        "id": visible_assignee.id,
                        "name": visible_assignee.name,
                        "color": visible_assignee.color,
                    }
                    if visible_assignee is not None
                    else None
                ),
                "assigned": was_assigned,
                "method": "auto" if was_assigned else None,
                "confidence": (
                    result.confidence if was_assigned else None
                ),
            },
        )
        return result

    def inject_measurement(measurement: Measurement) -> tuple[int, RecognitionResult]:
        measurement_id = database.insert(measurement)
        return measurement_id, measurement_callback(measurement_id, measurement)

    calibration_publisher = EventPublisher()
    calibration_gate = CalibrationGate()
    calibration_session = CalibrationSession(
        config_path=config_path,
        publish=lambda event: calibration_publisher.publish(
            str(event["event"]), event
        ),
        gate=calibration_gate,
    )
    calibration_gate.attach(calibration_session.feed)
    pairing_session = PairingSession(
        publish=lambda event: calibration_publisher.publish(
            str(event["event"]), event
        ),
    )

    app.extensions["wiifat"] = {
        "database": database,
        "status": status,
        "set_status": set_status,
        "on_measurement": measurement_callback,
        "on_progress": progress_callback,
        "publisher": publisher,
        "inject_measurement": inject_measurement,
        "calibration_gate": calibration_gate,
        "calibration_session": calibration_session,
        "pairing_session": pairing_session,
    }

    @app.template_filter("weight")
    def weight_filter(weight_kg: float) -> str:
        return f"{weight_kg:.2f} kg / {weight_kg * POUNDS_PER_KG:.1f} lb"

    @app.template_filter("timestamp")
    def timestamp_filter(timestamp: float) -> str:
        # Display at minute precision; storage keeps format_timestamp.
        return datetime.fromtimestamp(timestamp, timezone.utc).strftime(
            "%Y-%m-%dT%H:%MZ"
        )

    @app.get("/events")
    def events() -> Response:
        client = publisher.subscribe()
        initial_status = status_payload()

        def stream():
            try:
                yield _sse_message("status", initial_status)
                while True:
                    try:
                        yield client.get(timeout=15.0)
                    except queue.Empty:
                        yield ": ping\n\n"
            finally:
                publisher.unsubscribe(client)

        # Flask's threaded development server dedicates one thread to each
        # open SSE stream. That is acceptable for this home-LAN POC.
        return Response(
            stream(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    _THEME_STYLES = {"amber": _STYLE, "wii": _WII_STYLE, "plain": _PLAIN_STYLE}

    def _active_theme() -> str:
        cookie = request.cookies.get("theme")
        return cookie if cookie in _THEME_STYLES else "wii"

    def _theme_style() -> str:
        return _THEME_STYLES[_active_theme()]

    @app.post("/theme")
    def set_theme_route() -> Response:
        requested = request.form.get("theme", "")
        theme = requested if requested in _THEME_STYLES else "wii"
        referrer = urlsplit(request.referrer or "")
        target = referrer.path or url_for("dashboard")
        if referrer.query:
            target += f"?{referrer.query}"
        response = redirect(target)
        response.set_cookie("theme", theme, max_age=5 * 365 * 24 * 3600)
        return response

    @app.get("/calibrate")
    def calibrate_page() -> str:
        return render_template_string(
            _CALIBRATE_PAGE, style=_theme_style(), theme=_active_theme()
        )

    @app.post("/calibrate/start")
    def calibrate_start_route() -> Response:
        try:
            rounds = int(request.form.get("rounds", "1"))
        except ValueError:
            abort(400)
        if not 1 <= rounds <= 5:
            abort(400)
        check = bool(request.form.get("check"))
        if not calibration_session.start(rounds=rounds, check=check):
            abort(409)
        return Response(status=204)

    @app.post("/calibrate/answer")
    def calibrate_answer_route() -> Response:
        try:
            prompt_id = int(request.form.get("prompt_id", ""))
        except ValueError:
            abort(400)
        if not calibration_session.answer(prompt_id, request.form.get("text", "")):
            abort(409)
        return Response(status=204)

    @app.post("/calibrate/cancel")
    def calibrate_cancel_route() -> Response:
        calibration_session.cancel()
        return Response(status=204)

    @app.post("/pair/start")
    def pair_start_route() -> Response:
        if not pairing_session.start():
            abort(409)
        return Response(status=204)

    @app.post("/pair/cancel")
    def pair_cancel_route() -> Response:
        pairing_session.cancel()
        return Response(status=204)

    @app.post("/monitor/start")
    def monitor_start_route() -> Response:
        if not calibration_session.start_monitor():
            abort(409)
        return Response(status=204)

    @app.post("/monitor/stop")
    def monitor_stop_route() -> Response:
        calibration_session.stop_monitor()
        return Response(status=204)

    @app.get("/calibrate/events")
    def calibrate_events() -> Response:
        client = calibration_publisher.subscribe()
        snapshot = calibration_session.snapshot()
        snapshot["pairing"] = pairing_session.snapshot_data()

        def stream():
            try:
                yield _sse_message("snapshot", snapshot)
                while True:
                    try:
                        yield client.get(timeout=15.0)
                    except queue.Empty:
                        yield ": ping\n\n"
            finally:
                calibration_publisher.unsubscribe(client)

        return Response(
            stream(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/")
    def dashboard() -> str:
        window = _requested_chart_window()
        all_users = database.list_users()
        users = [user for user in all_users if not user.hidden]
        latest = database.fetch_dashboard_recent(20)
        summaries = []
        for user in users:
            history = database.fetch_for_user(user.id, newest_first=True)
            summaries.append(
                {"user": user, "latest": history[0] if history else None, "count": len(history)}
            )
        with status_lock:
            status_snapshot = BoardStatus(status.message, status.battery_pct)
        return render_template_string(
            _DASHBOARD,
            style=_theme_style(),
            theme=_active_theme(),
            status=status_snapshot,
            users=users,
            summaries=summaries,
            latest=latest,
            unclaimed=database.fetch_unassigned(20),
            users_by_id={user.id: user for user in all_users},
            unassigned_color=UNASSIGNED_COLOR,
            pounds_per_kg=POUNDS_PER_KG,
            window=window,
            windows=chart.CHART_WINDOWS,
        )

    @app.get("/user/<int:user_id>")
    def user_page(user_id: int) -> str:
        window = _requested_chart_window()
        user = database.get_user(user_id)
        if user is None:
            abort(404)
        return render_template_string(
            _USER_PAGE,
            style=_theme_style(),
            theme=_active_theme(),
            rename_style=_USER_RENAME_STYLE,
            user=user,
            history=database.fetch_for_user(user_id, newest_first=True),
            rename_script=_RENAME_SCRIPT,
            window=window,
            windows=chart.CHART_WINDOWS,
        )

    @app.get("/chart.png")
    def chart_all() -> Response:
        window = _requested_chart_window()
        return Response(
            chart.render_chart_png(
                database.path, window.days, now=time_fn(), theme=_active_theme()
            ),
            mimetype="image/png",
        )

    @app.get("/chart/<int:user_id>.png")
    def chart_user(user_id: int) -> Response:
        window = _requested_chart_window()
        if database.get_user(user_id) is None:
            abort(404)
        return Response(
            chart.render_chart_png(
                database.path,
                window.days,
                user_id=user_id,
                now=time_fn(),
                theme=_active_theme(),
            ),
            mimetype="image/png",
        )

    @app.post("/users")
    def create_user_route() -> Response:
        seed_text = request.form.get("seed_weight", "").strip()
        try:
            seed = float(seed_text) if seed_text else None
            measurement_text = request.form.get("measurement_id", "").strip()
            measurement = (
                database.fetch_measurement(int(measurement_text))
                if measurement_text
                else None
            )
            if measurement_text and measurement is None:
                raise KeyError("unknown measurement")
            previous_user_id = (
                measurement.user_id if measurement is not None else None
            )
            user = database.create_user(
                request.form.get("name", ""),
                None if measurement_text else seed,
            )
            if measurement is not None:
                database.assign_measurement(
                    measurement.id, user.id, method="manual", confidence=None
                )
                if previous_user_id is not None:
                    _rebuild_stored_belief(database, previous_user_id)
                _rebuild_stored_belief(database, user.id)
        except (KeyError, ValueError, sqlite3.IntegrityError) as exc:
            abort(400, str(exc))
        return redirect(url_for("dashboard"))

    @app.post("/users/<int:user_id>/reroll-color")
    def reroll_user_color_route(user_id: int) -> Response:
        try:
            database.update_user_color(user_id, color_from_key(str(time_fn())))
        except KeyError:
            abort(404)
        return redirect(request.referrer or url_for("dashboard"))

    @app.post("/users/<int:user_id>/rename")
    def rename_user_route(user_id: int) -> Response:
        wants_json = request.is_json or "application/json" in request.headers.get(
            "Accept", ""
        ).lower()
        submitted = request.get_json(silent=True) if request.is_json else request.form
        raw_name = submitted.get("name", "") if hasattr(submitted, "get") else ""
        if not isinstance(raw_name, str):
            raw_name = ""
        try:
            user = database.rename_user(user_id, raw_name)
        except DuplicateUserNameError:
            return _rename_error("That display name is already in use.", 409, wants_json)
        except ValueError:
            return _rename_error("Display name must not be empty.", 400, wants_json)
        except KeyError:
            return _rename_error("User not found.", 404, wants_json)
        if wants_json:
            return jsonify({"ok": True, "id": user.id, "name": user.name})
        return redirect(request.referrer or url_for("dashboard"))

    @app.post("/users/<int:user_id>/hidden")
    def set_user_hidden_route(user_id: int) -> Response:
        try:
            database.set_user_hidden(user_id, "hidden" in request.form)
        except KeyError:
            abort(404)
        return redirect(url_for("user_page", user_id=user_id))

    @app.post("/user/<int:user_id>/measurements")
    def add_manual_measurement_route(user_id: int) -> Response:
        if database.get_user(user_id) is None:
            abort(404)
        try:
            unit = request.form.get("unit", "kg").strip() or "kg"
            if unit not in ("kg", "lb"):
                raise ValueError("unit must be kg or lb")
            weight_kg = float(request.form.get("weight", ""))
            if unit == "lb":
                weight_kg /= POUNDS_PER_KG
            if not math.isfinite(weight_kg) or weight_kg <= 0.0:
                raise ValueError("weight must be finite and positive")
            entry_date = datetime.strptime(
                request.form.get("date", ""), "%Y-%m-%d"
            ).date()
            time_text = request.form.get("time", "").strip()
            entry_time = (
                datetime.strptime(time_text, "%H:%M").time()
                if time_text
                else datetime_time(12, 0)
            )
            today = datetime.fromtimestamp(time_fn()).date()
            if entry_date > today:
                raise ValueError("date must not be in the future")
            timestamp = (
                datetime.combine(entry_date, entry_time)
                .astimezone(timezone.utc)
                .timestamp()
            )
            database.insert_manual(user_id, weight_kg, timestamp)
            _rebuild_stored_belief(database, user_id)
        except KeyError:
            abort(404)
        except (OverflowError, ValueError) as exc:
            abort(400, str(exc))
        return redirect(url_for("user_page", user_id=user_id))

    @app.post("/measurements/<int:measurement_id>/delete")
    def delete_measurement_route(measurement_id: int) -> Response:
        try:
            measurement = database.fetch_measurement(measurement_id)
            if measurement is None:
                raise KeyError(f"unknown measurement id {measurement_id}")
            database.delete_measurement(
                measurement_id, timestamp=time_fn()
            )
            if measurement.user_id is not None:
                _rebuild_stored_belief(database, measurement.user_id)
        except KeyError:
            abort(404)
        except ValueError as exc:
            abort(400, str(exc))
        return redirect(request.referrer or url_for("dashboard"))

    @app.post("/assign")
    def assign_route() -> Response:
        try:
            measurement_id = int(request.form["measurement_id"])
            user_id = int(request.form["user_id"])
            measurement = database.fetch_measurement(measurement_id)
            user = database.get_user(user_id)
            if measurement is None or user is None:
                raise KeyError("unknown user or measurement")
            database.assign_measurement(
                measurement_id, user_id, method="manual", confidence=None
            )
            if measurement.user_id is not None and measurement.user_id != user.id:
                _rebuild_stored_belief(database, measurement.user_id)
            _rebuild_stored_belief(database, user.id)
        except (KeyError, ValueError) as exc:
            abort(400, str(exc))
        return redirect(request.referrer or url_for("dashboard"))

    @app.post("/unassign")
    def unassign_route() -> Response:
        try:
            measurement_id = int(request.form["measurement_id"])
            measurement = database.fetch_measurement(measurement_id)
            if measurement is None:
                raise KeyError(f"unknown measurement id {measurement_id}")
            database.unassign_measurement(measurement_id)
            if measurement.user_id is not None:
                _rebuild_stored_belief(database, measurement.user_id)
        except (KeyError, ValueError) as exc:
            abort(400, str(exc))
        return redirect(request.referrer or url_for("dashboard"))

    @app.get("/api/measurements")
    def api_measurements() -> Response:
        try:
            limit_text = request.args.get("limit", "").strip()
            limit = min(max(int(limit_text) if limit_text else 100, 0), 1000)
            selected = request.args.get("user")
            if selected is None or selected == "":
                measurements = database.fetch_recent(limit)
            elif selected == "unassigned":
                measurements = database.fetch_unassigned(limit)
            else:
                measurements = database.fetch_for_user(
                    int(selected), limit, newest_first=True
                )
        except ValueError as exc:
            abort(400, str(exc))
        return jsonify([_measurement_json(item) for item in measurements])

    @app.get("/api/users")
    def api_users() -> Response:
        return jsonify([_user_json(user) for user in database.list_users()])

    return app


def run(
    *,
    host: str = "127.0.0.1",
    port: int = 8480,
    db_path: str | None = None,
    config_path: str | None = None,
    idle_timeout_s: float = 15.0,
    no_activity_timeout_s: float = 300.0,
    scale_runner: Callable[..., int] = scale.run,
) -> int:
    """Run the POC threaded Flask server and its daemon background thread."""
    app = create_app(
        db_path, initial_status="Starting scale daemon…", config_path=config_path
    )
    extension = app.extensions["wiifat"]

    def daemon() -> None:
        try:
            scale_runner(
                db_path,
                config_path,
                idle_timeout_s=idle_timeout_s,
                no_activity_timeout_s=no_activity_timeout_s,
                on_measurement=extension["on_measurement"],
                on_status=extension["set_status"],
                on_progress=extension["on_progress"],
                calibration_gate=extension["calibration_gate"],
            )
        except Exception as exc:
            # The dashboard status alone is easy to miss on a headless
            # service; make the failure visible in the journal too.
            print(f"Scale daemon stopped: {exc}", file=sys.stderr, flush=True)
            extension["set_status"](f"Scale daemon stopped: {exc}")

    threading.Thread(target=daemon, name="wiifat-scale", daemon=True).start()
    app.run(host=host, port=port, threaded=True, use_reloader=False)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8480)
    parser.add_argument("--db", help="measurement database path")
    parser.add_argument("--config", help="calibration JSON path")
    parser.add_argument("--idle-timeout", type=scale.idle_timeout_arg, default=15.0)
    parser.add_argument(
        "--no-activity-timeout", type=scale.idle_timeout_arg, default=300.0
    )
    args = parser.parse_args(argv)
    return run(
        host=args.host,
        port=args.port,
        db_path=args.db,
        config_path=args.config,
        idle_timeout_s=args.idle_timeout,
        no_activity_timeout_s=args.no_activity_timeout,
    )


def _user_model(user: User) -> UserModel:
    last_seen = (
        datetime.fromisoformat(user.last_seen_ts.replace("Z", "+00:00")).timestamp()
        if user.last_seen_ts is not None
        else None
    )
    return UserModel(
        user.id,
        user.name,
        user.mu_kg,
        user.sigma_kg,
        last_seen,
        user.weigh_count,
    )


def _rebuild_stored_belief(database: Database, user_id: int) -> User:
    user = database.get_user(user_id)
    if user is None:
        raise KeyError(f"unknown user id {user_id}")
    updated = replay_belief(
        _user_model(user),
        (
            (measurement.weight_kg, measurement.timestamp)
            for measurement in database.fetch_for_user(user_id)
        ),
    )
    return database.update_user_model(
        user_id,
        mu_kg=updated.mu_kg,
        sigma_kg=updated.sigma_kg,
        last_seen_ts=(
            format_timestamp(updated.last_seen_ts)
            if updated.last_seen_ts is not None
            else None
        ),
        weigh_count=updated.weigh_count,
    )


def _measurement_json(item: Measurement) -> dict[str, object]:
    return {
        "id": item.id,
        "ts": format_timestamp(item.timestamp),
        "weight_kg": item.weight_kg,
        "weight_lb": item.weight_kg * POUNDS_PER_KG,
        "stdev_kg": item.stdev_kg,
        "battery_pct": item.battery_pct,
        "user_id": item.user_id,
        "assign_method": item.assign_method,
        "assign_confidence": item.assign_confidence,
        "source": item.source,
    }


def _user_json(user: User) -> dict[str, object]:
    return {
        "id": user.id,
        "name": user.name,
        "color": user.color,
        "created_ts": user.created_ts,
        "mu_kg": user.mu_kg,
        "sigma_kg": user.sigma_kg,
        "last_seen_ts": user.last_seen_ts,
        "weigh_count": user.weigh_count,
        "hidden": user.hidden,
    }


if __name__ == "__main__":
    raise SystemExit(main())
