# BAMBUddy Kiosk

Scanner-driven kiosk frontend for BAMBUddy filament management plus a local
Niimbot B1 label-printing agent. Two deployments are supported:

- **Native Pi**: Debian arm64, labwc compositor, everything local.
- **Remote Docker**: the Flask app is containerized; the print agent may be
  elsewhere.

The label print backend is selectable via `LABEL_DRIVER`: the legacy pinned
niimprintx CLI (default) or the recommended Niimblue Node CLI - see the print
driver sections below.

## Plan / architecture

```
[HID scanner] -> Chromium kiosk (labwc, 1024x600) -> Flask app (127.0.0.1:8080)
                                                       |
                                                       +--> BAMBUddy backend (BAMBUDDY_URL)
                                                       +--> label_agent (127.0.0.1:9111)
                                                              +--> print driver CLI (LABEL_DRIVER) -> Niimbot B1 (USB 3513:0002)
```

The kiosk app serves the facade (`web/`) and exposes `/health` plus the `/api/*`
routes the frontend uses: `/api/state`, `/api/scan`, `/api/assign`,
`/api/spools`, `/api/labels`, and (opt-in) `/api/system[/<action>]`. It proxies
data calls to BAMBUddy and print jobs to the label_agent; it never drives the
printer itself.

## Components and interfaces

| Component | Interface | Default bind |
|---|---|---|
| Kiosk web app | `app:app gunicorn --workers 1 --threads 4 --bind 127.0.0.1:8080` | `127.0.0.1:8080` |
| label_agent (separate service) | `POST /print`, bearer token | `127.0.0.1:9111` |
| BAMBUddy backend | HTTPS `BAMBUDDY_URL` | remote |
| Niimbot B1 printer | USB serial, stable by-id `3513:0002` | - |

Both services expose liveness: the kiosk app via `GET /health`, the label_agent
via `GET /health` (`{"status":"ok"}`).

## Hardware / kiosk notes

- Debian arm64, **labwc**. UI is Chromium in `--kiosk`. Do not replace existing
  labwc autostart entries: append a Chromium line (or create the file only if
  missing).
- Display **1024x600**, no scaling: `--force-device-scale-factor=1` and
  `--window-size=1024,600`.
- Scanner is a **HID keyboard wedge** (types the code then Enter). No camera, NFC
  or screen-scale logic.
- Printer USB vendor:product **`3513:0002`**; use the stable
  `/dev/serial/by-id/...` path (`ls -l /dev/serial/by-id/`).

## Configuration

Placeholders only - no secrets or site-specific hostnames are committed.

### Kiosk app

Native Pi reads `/etc/bambuddy-kiosk.env`; Docker reads `.env`. Same keys:

```env
BAMBUDDY_URL=https://bambuddy.example.com
BAMBUDDY_API_KEY=YOUR_API_KEY
LABEL_AGENT_URL=http://127.0.0.1:9111
LABEL_AGENT_TOKEN=YOUR_LABEL_AGENT_TOKEN
PRINTER_IDS=1,2
KIOSK_DEMO=0
```

| Variable | Meaning |
|---|---|
| `BAMBUDDY_URL` | Base URL of the BAMBUddy backend. |
| `BAMBUDDY_API_KEY` | API credential for the backend. |
| `LABEL_AGENT_URL` | Base URL of the label_agent. |
| `LABEL_AGENT_TOKEN` | Shared secret used to call the label_agent. |
| `PRINTER_IDS` | Optional comma-separated numeric printer IDs (`1,2`). |
| `KIOSK_DEMO` | `0` default (live data). Set `1` to enable demo data. |
| `KIOSK_SYSTEM_ACTIONS` | `0` default. Set `1` on the native Pi install to enable the Settings modal's Shutdown / Reboot / Shutdown App / Restart App actions (see [System actions](#system-actions)). Meaningless under Docker - leave it `0`. |

The kiosk `GET /health` reports `demo`, `bambuddy_url`, `label_agent_url`,
`printer_ids` from these variables.

### System actions

Optional, opt-in: the kiosk Settings modal can shut down or reboot the Pi and
stop or restart the kiosk app. Gated by `KIOSK_SYSTEM_ACTIONS=1` **and** the
request originating from the Pi itself (loopback `127.0.0.1`/`::1`) - a remote
browser on the LAN never triggers them.

The kiosk service runs unprivileged as `bambuddy` with `NoNewPrivileges=true`,
so it cannot call sudo. Privileged work instead goes through a root systemd
template unit started over D-Bus, authorised by a narrow polkit rule that lets
`bambuddy` start exactly
`bambuddy-kiosk-action@{poweroff,reboot,app-stop,app-restart,display-off,display-on}.service`
- nothing else, and no stop/restart of other units.

Native Pi install (the script ships in the repo; no extra install step for it):

```sh
sudo cp deploy/bambuddy-kiosk-action@.service /etc/systemd/system/
sudo cp deploy/50-bambuddy-kiosk-actions.rules /etc/polkit-1/rules.d/
sudo systemctl daemon-reload
# then set KIOSK_SYSTEM_ACTIONS=1 in /etc/bambuddy-kiosk.env and restart:
sudo systemctl restart bambuddy-kiosk
```

What each action does (`POST /api/system/<action>`, empty JSON `{}` body):

| Action | Effect |
|---|---|
| `poweroff` | Shuts the Pi down (`systemctl poweroff`). |
| `reboot` | Reboots the Pi (`systemctl reboot`). |
| `app-restart` | Restarts the `bambuddy-kiosk` service; the kiosk page reloads itself once the app is back. |
| `app-stop` | **Shutdown App**: closes only the kiosk Chromium window (matched on its `--user-data-dir=...bambuddy-kiosk/chromium` argument). All services keep running and the Pi drops to the plain desktop. |

The API reports availability via `GET /api/system` -> `{"actions": true|false}`.

### Display power control

Optional, opt-in: the kiosk Settings modal can turn the kiosk screen off (and
back on) after an idle period. Like system actions it is gated by
`KIOSK_DISPLAY_CONTROL=1` **and** a loopback request - a remote browser never
triggers it. The screen is put to sleep with **DPMS** via `wlopm` (it keeps the
output enabled, so touch input still reaches Chromium - never use
`wlr-randr --off`), and the idle threshold comes from
`KIOSK_DISPLAY_IDLE_MINUTES` (1..240, default 15; clamped, non-integer -> 15).

Native Pi only: the display belongs to the `pi` user's labwc Wayland session,
not to the `bambuddy` service, so the root action unit resolves the `pi`
user's Wayland socket and runs `wlopm` as that user. This has no effect under
Docker.

```sh
# Required helper (once):
sudo apt install wlopm
```

The action is authorised by the same polkit rule as system actions, so if that
rule is ever updated it must be re-installed (this file is not auto-deployed):

```sh
sudo install -m 0644 deploy/50-bambuddy-kiosk-actions.rules /etc/polkit-1/rules.d/
```

If Pi OS screen blanking is enabled (e.g. a `swayidle` autostart that calls
`wlr-randr`/`swaymsg output ... dpms`), disable it so the desktop never fights
the kiosk for the display. Disable swayidle or remove its `dpms` command, then
restart the session.

| Variable | Meaning |
|---|---|
| `KIOSK_DISPLAY_CONTROL` | `0` default. Set `1` on the native Pi install to enable the Settings modal's screen-off/on actions. |
| `KIOSK_DISPLAY_IDLE_MINUTES` | `15` default. Minutes of inactivity before the screen is turned off; clamped to 1..240, non-integer -> 15. |

`GET /api/system` also reports the display capability and idle threshold as
`{"actions": bool, "display": bool, "displayIdleMinutes": int}`. The actions
endpoint is `POST /api/display/<on|off>` (empty JSON `{}`), returning 200
`{"ok": true, "display": "<state>"}` or 502 `{"error": "display control failed"}`.

### BAMBUddy integration and scope

- The kiosk keeps no local inventory: printer, AMS, spool and location data (and
  any assignments) come from the BAMBUddy server. Nothing is cached or stored on
  the Pi beyond the rendered label.
- Grant `BAMBUDDY_API_KEY` only what the kiosk uses: read of printers/AMS/spools/
  locations/state, plus the mutations the UI performs (assign a spool, create a
  spool, print a label). No admin/global scope is required.

### Quick demo start

To see the UI without a backend, enable explicit demo mode and leave
`BAMBUDDY_URL`/`BAMBUDDY_API_KEY` blank:

```sh
echo 'KIOSK_DEMO=1' | sudo tee -a /etc/bambuddy-kiosk.env
sudo systemctl restart bambuddy-kiosk
```

### label_agent

Loaded from `/etc/bambuddy-label-agent.env` (see `deploy/label-agent.env.example`):

| Variable | Meaning |
|---|---|
| `LABEL_AGENT_TOKEN` | Same shared secret; protects `POST /print` (fails closed). |
| `LABEL_DRIVER` | Print backend: `niimprintx` (legacy, default) or `niimblue` (recommended). |
| `NIIMPRINT_PATH` | Absolute path to the niimprintx CLI entry (legacy `niimprintx` only). |
| `NIIMBLUE_CLI` | Absolute path to the niimblue CLI entry (`LABEL_DRIVER=niimblue` only). |
| `NIIMBOT_DEVICE` | Stable serial path, e.g. `/dev/serial/by-id/...`. |
| `NIIMPRINT_PYTHON` | Optional; interpreter for the driver venv (default `sys.executable`). |

`NIIMPRINT_PATH` is an absolute path to the CLI entry, not a directory listing:
the agent runs `<NIIMPRINT_PYTHON> <NIIMPRINT_PATH> -m b1 -c usb -a <DEVICE> -i <FILE> -d 5`.
For the pinned repo the entry is the `niimprint` package directory (it contains
`__main__.py`). Its `__main__.py` does `from niimprint import ...`, so the parent
of that entry must be importable: ensure the clone root (or a copy of the
`niimprint` package under `/opt/bambuddy-kiosk`) is on `PYTHONPATH`. The
label_agent unit already sets `PYTHONPATH=/opt/bambuddy-kiosk`, so vendoring the
`niimprint` package at `/opt/bambuddy-kiosk/niimprint` and setting
`NIIMPRINT_PATH=/opt/bambuddy-kiosk/niimprint` requires no unit change.

## Print driver (Niimblue Node CLI) - recommended

The Niimblue USB B1 CLI is the recommended backend (see `LABEL_DRIVER` above). It
is an npm package, so it needs a system Node.js plus the node-gyp build toolchain;
it is documented separately from the legacy niimprintx driver below.

Verified on Pi Debian arm64 with system **Node v20.19.2 / npm 9.2.0**. That is
the hardware-tested baseline; any maintained Node **LTS** also works for fresh
installs - Node 24 is **not** required by this CLI.

0. Install a system Node.js and the node-gyp toolchain (a C++ compiler and
   Python 3). The label_agent unit runs with `ProtectHome=true` and a bare system
   `PATH`, so an nvm-managed Node under `$HOME` is neither visible nor on `PATH`;
   install Node system-wide (NodeSource or a tarball under `/usr/local`) so
   `node` resolves for the service:

```sh
sudo apt install -y build-essential python3        # node-gyp needs a compiler + python
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt install -y nodejs
node --version && npm --version                     # system node, not $HOME/.nvm
```

1. Install the package. Run as root, or pre-create/chown the prefix to a user the
   agent can read (root-owned is fine; the service only needs read/execute):

```sh
sudo npm install --prefix /opt/bambuddy-niimblue @mmote/niimblue-node@1.4.1
```

2. Configure the label_agent env (table above): set `LABEL_DRIVER=niimblue`, an
   absolute `NIIMBLUE_CLI` and a stable `NIIMBOT_DEVICE`:

```env
LABEL_DRIVER=niimblue
NIIMBLUE_CLI=/opt/bambuddy-niimblue/node_modules/.bin/niimblue-cli
NIIMBOT_DEVICE=/dev/serial/by-id/...
```

The agent invokes `NIIMBLUE_CLI print --transport serial --address <DEVICE>
--print-task B1 --print-direction top --label-width 320 --label-height 240
<FILE>`. 320x240 matches the rendered image and stays under the B1 384 px max
width. As with the legacy driver, the CLI only reports that a print was **sent**;
it does not confirm the paper ejected, so acceptance is a manual check including
a visible QR rescan (see First test print and acceptance).

## Print driver (niimprintx) - pinned (legacy, optional)

This is the default `LABEL_DRIVER` and remains supported, but Niimblue above is
recommended for new installs.

Clone **`https://github.com/niimbot/niimprintx.git`** and pin to commit
**`be39f68c16a5a7dc1b09bb173700d0ee1ec9cb66`**. The driver targets Python ~3.11,
while Pi OS ships 3.13, so use a separate 3.11 venv (e.g. via `uv`). The label
agent unit sets `ProtectHome=true`, so the interpreter and venv must live under
`/opt`; tell uv to keep its managed 3.11 install there too:

```sh
export UV_PYTHON_INSTALL_DIR=/opt/uv-python
uv python install 3.11
git clone https://github.com/niimbot/niimprintx.git /opt/niimprintx
git -C /opt/niimprintx checkout be39f68c16a5a7dc1b09bb173700d0ee1ec9cb66
uv venv /opt/niimprintx/.venv --python 3.11
uv pip install --python /opt/niimprintx/.venv/bin/python \
  click==8.1.7 pillow==10.1.0 pyserial==3.5
```

Then place the pinned `niimprint` package where the label_agent can import it.
The unit sets `PYTHONPATH=/opt/bambuddy-kiosk`, so copy it there; then
`NIIMPRINT_PATH=/opt/bambuddy-kiosk/niimprint` needs no unit change:

```sh
sudo cp -r /opt/niimprintx/niimprint /opt/bambuddy-kiosk/
```

`uv venv` is unseeded, so verify by importing, not with `pip show`:

```sh
/opt/niimprintx/.venv/bin/python -c "import click, serial, PIL; print('driver deps ok')"
```

Set `NIIMPRINT_PYTHON=/opt/niimprintx/.venv/bin/python` (the /opt path is visible
to the service under `ProtectHome=true`).

The interface the label_agent expects (flags confirmed against the pinned
`--help`): `python <entry> -m b1 -c usb -a <DEVICE> -i <FILE> -d 5`, with
`-m/--model`, `-c/--conn`, `-a/--addr`, `-i/--image`, `-d/--density` (1-5),
`-r/--rotate` (0/90/180/270).

B1 maximum image width is 384 px; the agent renders 320x240, which fits. The
driver asserts width and aborts if exceeded. The driver only reports that a print
was **sent** - it does not confirm paper ejected, so acceptance is a manual check.

## Native Pi install

0. Prereqs: Debian arm64, labwc, Chromium, `python3`/`python3-venv`, HID scanner,
   B1 printer on USB.
1. Create a nonroot account for the services (the same account owns both units):

```sh
sudo useradd --create-home --shell /usr/sbin/nologin bambuddy
sudo usermod -aG dialout bambuddy   # needed only by the label_agent
```

2. Clone the repo into `/opt/bambuddy-kiosk`. It may stay root-owned; the
   services only need read/execute access:

```sh
sudo git clone https://github.com/sepffuzzball/bambuddy-kiosk.git /opt/bambuddy-kiosk
sudo chmod -R a+rX /opt/bambuddy-kiosk
```

3. Create the app venv and install dependencies as root (the same venv is shared
   by the kiosk app and the label_agent):

```sh
sudo python3 -m venv /opt/bambuddy-kiosk/.venv
sudo /opt/bambuddy-kiosk/.venv/bin/pip install -r /opt/bambuddy-kiosk/requirements.txt
```

4. Create the env file and install the kiosk unit:

```sh
sudo install -o root -g root -m 640 /dev/null /etc/bambuddy-kiosk.env
sudo nano /etc/bambuddy-kiosk.env
sudo cp deploy/kiosk.service /etc/systemd/system/bambuddy-kiosk.service
sudo systemctl daemon-reload
sudo systemctl enable --now bambuddy-kiosk
```

5. Install the label_agent (separate unit, port 9111). Copy the example, then
   edit it (token, device, niimprint paths) **before** enabling:

```sh
sudo cp deploy/label-agent.service /etc/systemd/system/bambuddy-label-agent.service
sudo cp deploy/label-agent.env.example /etc/bambuddy-label-agent.env
sudo chmod 600 /etc/bambuddy-label-agent.env
sudo nano /etc/bambuddy-label-agent.env   # token, NIIMBOT_DEVICE, NIIMPRINT_*
sudo systemctl daemon-reload
sudo systemctl enable --now bambuddy-label-agent
```

6. Start Chromium kiosk on labwc without clobbering existing autostart (appends;
   create only if missing):

```sh
mkdir -p ~/.config/labwc
cat >> ~/.config/labwc/autostart <<'EOF'
chromium --kiosk --noerrdialogs --disable-session-crashed-bubble \
  --window-size=1024,600 --force-device-scale-factor=1 \
  http://127.0.0.1:8080 &
EOF
```

## Remote Docker install

```sh
cp .env.example .env     # fill in the table above
docker compose up -d --build
```

Inside the container `127.0.0.1` is the container, not the host, so
`LABEL_AGENT_URL=http://127.0.0.1:9111` reaches the agent only if the container
shares the host network. To reach a label_agent on the Docker **host**, use one of:

- Linux host networking - the container shares the host's `127.0.0.1`, so the
  agent URL above works. Add a Compose override:

  `compose.override.yaml`:
  ```yaml
  services:
    app:
      network_mode: host
      ports: []
  ```
  (If the agent is on another machine, first open a tunnel to the host:
  `ssh -L 9111:127.0.0.1:9111 host`.)

- Host-gateway alias (Linux only): add `extra_hosts:
  ["host.docker.internal:host-gateway"]` to the app service, then set
  `LABEL_AGENT_URL=http://host.docker.internal:9111`.

- TLS LAN URL if the agent is behind a reverse proxy with a LAN certificate:
  `LABEL_AGENT_URL=https://print.lan:8443`. Do not expose the agent raw.

The container listens on `0.0.0.0:8080`; the **host** publish is `KIOSK_BIND`
(default `127.0.0.1:8080`). Set `KIOSK_BIND=0.0.0.0:8080` to expose it.

## Security / networking

- Trusted LAN only. Both services default to localhost: kiosk `127.0.0.1:8080`,
  label_agent `127.0.0.1:9111` (override the label_agent bind via `GUNICORN_BIND`).
- If the label_agent is remote, do not expose it raw: use TLS (reverse proxy) or
  an SSH tunnel (`ssh -L 9111:127.0.0.1:9111 host`), and keep `LABEL_AGENT_TOKEN`.
- No secrets, private serials or site-specific hostnames are committed.

## First test print + acceptance

Do this with a person at the device. The printer must be USB-attached, powered,
and loaded. The scanner must send characters plus Enter.

**Preflight (no printer):**

1. `curl -i http://127.0.0.1:8080/health` -> HTTP 200 and `"ok": true`. Confirm
   only that it is healthy - it does not expose secrets; the `demo` field is
   `true` only when `KIOSK_DEMO=1`.
2. Load the kiosk URL (Chromium on the Pi, or `http://127.0.0.1:8080` via tunnel)
   and confirm the Machine / Inventory / Location views render.
3. Confirm the label_agent is reachable and accepts the token; without a valid
   bearer token `POST /print` returns 401.

**QR codes the facade accepts** (scan with the HID wedge):

| Scan code | Expected action |
|---|---|
| `bambuddy-kiosk:spool:<ID>` | open the spool |
| `bambuddy-kiosk:printer:<ID>` | target the printer |
| `bambuddy-kiosk:location:<ID>` | target the bin |
| `bambuddy-kiosk:ams:<PRINTER_ID>:<AMS_ID>` | target the AMS slot |

**Acceptance steps (manual, physical):**

1. Start both units and confirm the UI is on the kiosk display.
2. Confirm `/health` responds OK (as in step 1 above).
3. Scan `bambuddy-kiosk:spool:<ID>` - spool detail opens. Scan the `printer:`,
   `location:` and `ams:` codes and confirm the matching target action appears.
4. Trigger a print: tap **Reprint label** on a spool/location, or complete the
   Add-spool wizard. The facade POSTs `/api/labels`; the label_agent renders a
   320x240 QR label and runs the configured print driver (`LABEL_DRIVER` -
   legacy niimprintx or Niimblue). The driver reports **sent**; the B1
   physically ejects a label - a manual check (the driver does not confirm it).
5. Rescan the ejected label with the HID wedge: it must visibly scan and open the
   matching spool/location target on the kiosk. This visible QR rescan is the
   real acceptance that the printed label encodes the right target, since the
   driver only reports **sent**. If it does not rescan, the label is bad - do
   not pass it.
6. Failure path: unplug the printer and retry. Expect a clear error and no label.

## Tests

The supported test entrypoint is `npm test`. It runs both suites in sequence:

1. The JS scanner/UI-logic suite: `node --test tests/*.test.mjs`
2. The Python unit suite in the project virtualenv:
   `.venv/bin/python -m unittest discover -s tests -p 'test_*.py'`

Create the virtualenv and install the Python dependencies first; `npm test`
requires `.venv/bin/python` to exist at that path:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
npm test
```

The Python suite never touches the printer (subprocess calls are mocked) and
needs only the project dependencies. There is no `package-lock`, so no `npm ci`.

To run the JS suite alone on Linux (no Python venv required):

```sh
npm run test:ui
```
