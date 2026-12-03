# BAMBUddy Kiosk

Scanner-driven kiosk frontend for BAMBUddy filament management plus a local
Niimbot B1 label-printing agent. Two deployments are supported:

- **Native Pi**: Debian arm64, labwc compositor, everything local.
- **Remote Docker**: the Flask app is containerized; the print agent may be
  elsewhere.

## Plan / architecture

```
[HID scanner] -> Chromium kiosk (labwc, 1024x600) -> Flask app (127.0.0.1:8080)
                                                       |
                                                       +--> BAMBUddy backend (BAMBUDDY_URL)
                                                       +--> label_agent (127.0.0.1:9111)
                                                              +--> niimprintx CLI -> Niimbot B1 (USB 3513:0002)
```

The kiosk app serves the facade (`web/`) and exposes `/health` plus the `/api/*`
routes the frontend uses: `/api/state`, `/api/scan`, `/api/assign`,
`/api/spools`, and `/api/labels`. It proxies data calls to BAMBUddy and print
jobs to the label_agent; it never drives the printer itself.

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

The kiosk `GET /health` reports `demo`, `bambuddy_url`, `label_agent_url`,
`printer_ids` from these variables.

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
| `NIIMPRINT_PATH` | Absolute path to the niimprintx CLI entry. |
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

## Print driver (niimprintx) - pinned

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
   320x240 QR label and runs the pinned CLI. The driver reports **sent**; the B1
   physically ejects a label - a manual check (the driver does not confirm it).
5. Failure path: unplug the printer and retry. Expect a clear error and no label.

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
