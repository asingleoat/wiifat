# wiifat

Turn a Wii Balance Board into a calibrated, multi-user bathroom scale with
automatic logging and a live web dashboard — on stock Linux, with no extra
hardware. The board pairs over Bluetooth, weigh-ins are captured
automatically when someone steps on, recognized users are assigned by a
Bayesian model, and weight history renders as per-user trend charts. The
board also remains usable as a regular input device (e.g. a real Balance
Board in Dolphin).

## Features

- **Automatic scale**: step-on detection, stable-window capture, dynamic
  tare, SQLite logging — no buttons, no app on your phone.
- **Real calibration** (`wiifat calibrate`, or the guided wizard on the
  dashboard's Board setup page): per-cell gains and offsets from one small
  kitchen-scale-verified mass plus two unweighed heavy objects (water
  jugs). Recovers offsets that taring cannot see — including cells whose
  readings clip to zero. While the web wizard runs, the daemon pauses
  weighing and auto power-off, then reloads the new fit when it finishes.
  Math and identifiability analysis in
  [docs/calibration.md](docs/calibration.md).
- **Browser-first setup**: the dashboard footer links a Board setup page
  that covers the whole quickstart without a terminal — Bluetooth pairing
  (it tells you when to press SYNC), a live readout of uncalibrated raw
  cell values, and the calibration wizard, all streamed over SSE with
  errors and remedies surfaced on the page.
- **Multi-user**: named users with per-user colors; weigh-ins auto-assigned
  by a Bayesian recognizer (per-user weight belief + an explicit
  unknown-person hypothesis), ambiguous ones queue for a one-tap claim.
- **Live dashboard** (`wiifat serve`): readiness and measurement progress in
  real time over SSE, weigh-in results as they happen, per-user EWMA trend
  charts with lb/week slopes, battery status, JSON API.
- **Themes**: three looks — a Wii-nostalgia default, an amber plasma
  console, and a plain fallback — switchable per browser from the page
  footer; the charts restyle to match.
- **Battery-aware**: the daemon powers the board off (Bluetooth disconnect)
  15 s after a weigh-in or 5 min of inactivity; the board's power button
  wakes it. Battery percentage is logged with every measurement.
- **NixOS module**: `services.wiifat` runs the whole thing as a systemd
  service.

## Themes

The footer selector switches between three looks; the choice persists in a
cookie and the matplotlib charts follow it. Screenshots show synthetic demo
data.

**Wii** (default) — the glossy white-and-sky-blue console look, rebuilt
from scratch (colors, gradients and shapes only; no Nintendo assets), set
in M PLUS Rounded 1c:

![Wii theme dashboard](docs/screenshots/wii-dashboard.png)

**Amber console** — a late-80s monochrome plasma panel built on the
vendored [Amber Console](https://github.com/DutchDiederik/AmberConsole)
framework (BSD-3), VT323 charts included:

![Amber console theme dashboard](docs/screenshots/amber-dashboard.png)

**Plain** — the unthemed original, for when you just want a web page.

## How it works

```
Balance Board ──BT──▶ BlueZ (wiimote plugin handles Nintendo pairing)
                         │
                         ▼
              kernel hid-wiimote driver
                   │              │
                   ▼              ▼
        /dev/input/event*    /dev/hidraw*
        (this project)       (Dolphin "Real Wii Remote")
```

The kernel driver applies the board's factory calibration and exposes the
four load cells as evdev ABS axes in units of 1/100 kg at ~70 Hz. wiifat
reads those, applies its own calibration on top (factory offsets can be off
by kilograms — see below), and runs a state machine that turns frames into
logged measurements.

## Requirements

- A Wii Balance Board (RVL-WBC-01) with batteries.
- Linux with the `hid-wiimote` kernel module and BlueZ built with its
  wiimote plugin (both standard in mainstream distro kernels/packages).
- Read access to `/dev/input/event*` for the user running wiifat — being in
  the `input` group is the usual way.
- Nix for the dev shell and package build (`nix develop` / `nix build`);
  dependencies are plain Python (evdev, flask, matplotlib) if you prefer to
  package them yourself (see `pyproject.toml`).

## Quickstart

### 1. Start the server

```sh
nix develop
python -m wiifat serve          # scale daemon + dashboard on 127.0.0.1:8480
```

This comes first: every later step runs from the dashboard's **Board
setup** page, linked in its footer. (For a permanent systemd install see
the NixOS deployment section below — the quickstart is the same against
it.)

Getting a machine from zero to a running server — input-group access,
BlueZ settings, service wiring — is exactly the kind of chore a coding
agent does well. Point one (Claude Code or similar) at this repository and
ask it to get `wiifat serve` running; this README plus the nix dev shell
contain everything it needs.

### 2. Pair

From the Board setup page, **Start pairing** — or from a terminal:

```sh
./scripts/pair.sh
```

Either way, press the red SYNC button inside the battery compartment
while it scans (LEDs blink ~20 s per press; press again if needed). The
flow pairs, trusts, and connects; from then on the board's front power
button reconnects it. If the connect is rejected, BlueZ ≥ 5.62 defaults to
`ClassicBondedOnly=true` in `/etc/bluetooth/input.conf`, which some Wii
peripherals trip over — set it to `false` (NixOS:
`hardware.bluetooth.input.General.ClassicBondedOnly = false;`).

### 3. Sanity-check

From the Board setup page, **Start readout** — or from a terminal:

```sh
python -m wiifat monitor
```

Either shows a live readout of all four cells plus the total, straight
from the board and uncalibrated: put a known weight on and expect the
total to land only in the right neighborhood.

### 4. Calibrate

From the Board setup page, **Start calibration** — or from a terminal:

```sh
python -m wiifat calibrate --check
```

You need: one precisely known mass (anything your kitchen or coffee scale
can verify — sub-kilogram is fine) and two heavy unweighed objects (full
water jugs work), each of which is heavy enough to pull all four corner
measurements positive when the weight is placed in the center of the
board. The guided
flow takes about ten minutes and prints fitted gains, offsets, the inferred
jug weights, and warnings if the session is under-constrained. The standing
check at the end (the checkbox on the page; `--check` in the CLI) has you
stand on the board to compare raw vs corrected readings.
Why this procedure and not "put a weight on each corner": see
[docs/calibration.md](docs/calibration.md).

### 5. Daily use

Press the board's power button, step on, walk away. The
dashboard shows readiness ("step on to weigh"), a live stability progress
bar while measuring, and the result with its user assignment; the board
powers itself off shortly after.

Everything also has a CLI fallback for headless or scripted use:
`wiifat scale` (logging daemon without the web UI), `wiifat log`,
`wiifat chart`, `wiifat monitor`, and `wiifat calibrate`.

## NixOS deployment

```nix
# flake input: wiifat.url = "github:<you>/wiifat"; or import nix/module.nix
# directly from a checkout — it callPackages the build from your nixpkgs.
imports = [ wiifat.nixosModules.default ];
services.wiifat = {
  enable = true;
  host = "0.0.0.0";        # expose to LAN (default 127.0.0.1)
  openFirewall = true;
  # user / dbPath / calibrationPath configurable; defaults run as a
  # DynamicUser with state under /var/lib/wiifat
};
```

The unit gets `SupplementaryGroups = [ "input" ]` for evdev access and can
bind privileged ports (`port = 80`) via an ambient capability.

### Recommended: a LAN name

The nicest daily driver is typing `wiifat` into any browser on your
network. Keep the service loopback-only (the default) and put three small
pieces in front of it:

```nix
services.wiifat.enable = true;   # loopback-only on 127.0.0.1:8480

# 1. A name-based nginx vhost as the LAN-facing front door; it shares
#    port 80 with anything else this machine hosts.
services.nginx.enable = true;
services.nginx.virtualHosts."wiifat.home.arpa" = {
  listen = [ { addr = "0.0.0.0"; port = 80; } ];
  locations."/".proxyPass = "http://127.0.0.1:8480";
};
```

2. **A DNS record**: point `wiifat.home.arpa` at this machine in whatever
   answers DNS for your LAN (Pi-hole, router, dnsmasq…), substituting your
   own home domain for `home.arpa`.
3. **A search domain**: have DHCP hand out that domain as the DNS search
   suffix, so resolvers expand the bare word `wiifat` to
   `wiifat.home.arpa`.

Then `wiifat/` in the address bar lands on the dashboard — the trailing
slash stops browsers from treating a lone word as a web search, and after
the first visit autocomplete takes over. The service itself never listens
on the LAN; nginx is the single point of exposure, and the one place to
add auth or TLS later.

**No configurable DNS on the network?** Two alternatives:

- **mDNS**: skip nginx and DNS records entirely. Let the service face the
  LAN itself —

  ```nix
  services.wiifat = { enable = true; host = "0.0.0.0"; port = 80; openFirewall = true; };
  services.avahi = { enable = true; publish.enable = true; publish.addresses = true; };
  ```

  — and the dashboard is `http://<hostname>.local/` from any mDNS-capable
  client (macOS and Windows out of the box, Linux with `nss-mdns`). On a
  dedicated machine such as a Pi, set the hostname to `wiifat` and the URL
  becomes `http://wiifat.local/`.
- **Per-client hosts entries**: add `<machine-ip> wiifat` to each
  client's hosts file. Blunt, but dependable and zero-infrastructure.

**Security note**: the dashboard is plain unauthenticated HTTP by design —
anyone on your network can see weights and edit users. Keep it on a trusted
LAN, or put auth/TLS in a reverse proxy in front.

## Board behavior worth knowing

- **Power**: the board stays powered exactly as long as a Bluetooth
  connection is held — it has no idle shutoff of its own (on a Wii, the
  console closes the link). Only a Bluetooth-level disconnect powers it
  off; wiifat's daemon does this automatically. Battery level appears at
  `/sys/class/power_supply/wiimote_battery_<mac>/capacity`.
- **Offsets can be large and invisible**: cells report unsigned values, so
  a cell with a negative zero-offset reads exactly 0 until enough load
  covers it. On the development unit one cell hid −2.52 kg this way —
  weight that silently vanished from every uncalibrated reading. Taring
  cannot fix this; calibration can.
- **Steam**: if running, Steam may open the board as a "controller". It
  does not grab it exclusively and doesn't interfere; to hide it from
  Steam, set `SDL_GAMECONTROLLER_IGNORE_DEVICES=0x057e/0x0306`.

## Dolphin

Controllers → Emulate the Wii's Bluetooth adapter → Real Balance Board.
Dolphin talks hidraw, so grant access with a udev rule:

```
KERNEL=="hidraw*", ATTRS{idVendor}=="057e", MODE="0660", TAG+="uaccess"
```

## License

[MIT](LICENSE)
