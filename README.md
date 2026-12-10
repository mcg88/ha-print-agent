# Print agent (Home Assistant add-on)

Prints PDF jobs from a web print queue on a network printer on the local network.

The add-on polls the server for queued jobs (outgoing HTTPS requests only - no port forwarding or remote access
needed), downloads each PDF and prints it through CUPS with driverless printing (AirPrint / IPP Everywhere), then
reports the result back. The printer is found by its Bonjour announcement on the local network, so it doesn't need
a fixed IP address.

## Install

1. Home Assistant -> **Settings -> Apps** (called Add-ons in older versions) **-> app store -> ⋮ -> Repositories**,
   add `https://github.com/mcg88/ha-print-agent`.
2. Install **Print Agent** (it builds on the device; this takes a few minutes).
3. **Configuration** tab:
   - `server_url`: the print server's base URL.
   - `token`: the server's agent token.
   - `printer_name`: part of the printer's name or model. Can be left blank when it's the only printer on the
     network; the **Log** tab lists every printer found.
   - `printer_url`: optional, skips discovery (e.g. `ipp://192.168.1.50:631/ipp/print`).
   - `color`: off (default) prints in grayscale; turn on to print in color.
   - `quality`: `draft` (default, saves toner), `normal` or `high`. Printers without a draft mode print normally.
4. Start it. The log shows the printer it chose.

## Server API

All requests send `Authorization: Bearer <token>`.

- `POST {server_url}/api/print-agent/claim` with `{version, printer, printers}` - heartbeat; returns
  `{job: {id, title, url}}` for the next queued job (`url` is a short-lived link to the PDF) or `{job: null}`.
- `POST {server_url}/api/print-agent/jobs/{id}` with `{status: "printed" | "failed", error?, printer?}`.

Requires Home Assistant OS (or Supervised), with Home Assistant and the printer on the same network.
