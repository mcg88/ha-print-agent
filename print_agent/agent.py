"""Print agent (Home Assistant add-on).

Polls a server for queued print jobs, downloads each PDF and prints it through a local CUPS
queue pointed at the network printer. The printer is found by its Bonjour/mDNS announcement (the same way AirPrint
finds it), so its IP address can change; set printer_url to skip discovery.

Server API (Authorization: Bearer <token>):
  POST {server_url}/api/print-agent/claim       {version, printer, printers, heartbeat} -> {job: {id, title, url} | null}
  POST {server_url}/api/print-agent/jobs/{id}   {status: printed|failed, error?, printer?}
"""

import json
import os
import re
import subprocess
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from zeroconf import IPVersion, ServiceBrowser, ServiceListener, Zeroconf

VERSION = "0.3.0"
OPTIONS_FILE = "/data/options.json"
QUEUE = "agent"
JOB_PDF = "/tmp/print-job.pdf"
PRINT_TIMEOUT_S = 300
REDISCOVER_EVERY_S = 600
ACTIVE_WINDOW_S = 600  # poll fast for this long after a job, then fall back to idle_poll_seconds
HEARTBEAT_EVERY_S = 50  # the server only stores the heartbeat when asked to, saving a write per poll
QUALITY = {"draft": "3", "normal": "4", "high": "5"}  # IPP print-quality values


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def load_options():
    with open(OPTIONS_FILE) as f:
        opts = json.load(f)
    opts["server_url"] = opts["server_url"].rstrip("/")
    return opts


# ---------------------------------------------------------------- discovery


class _Collector(ServiceListener):
    def __init__(self):
        self.names = set()

    def add_service(self, zc, type_, name):
        self.names.add((type_, name))

    def update_service(self, zc, type_, name):
        self.names.add((type_, name))

    def remove_service(self, zc, type_, name):
        pass


def discover_printers(wait_s=6):
    """Every IPP printer announcing itself on the local network: [{name, model, uri}]."""
    zc = Zeroconf(ip_version=IPVersion.V4Only)
    try:
        collector = _Collector()
        ServiceBrowser(zc, ["_ipp._tcp.local."], collector)
        time.sleep(wait_s)
        printers = []
        for type_, name in sorted(collector.names):
            info = zc.get_service_info(type_, name, timeout=3000)
            if not info:
                continue
            addrs = info.parsed_addresses()
            if not addrs:
                continue
            props = {
                (k.decode(errors="replace") if isinstance(k, bytes) else str(k)): (
                    v.decode(errors="replace") if isinstance(v, bytes) else (v or "")
                )
                for k, v in (info.properties or {}).items()
            }
            rp = props.get("rp", "ipp/print").lstrip("/")
            printers.append(
                {
                    "name": name[: -len(type_) - 1] if name.endswith("." + type_) else name,
                    "model": props.get("ty", ""),
                    "uri": f"ipp://{addrs[0]}:{info.port}/{rp}",
                }
            )
        return printers
    finally:
        zc.close()


def pick_printer(printers, wanted):
    if wanted:
        w = wanted.lower()
        for p in printers:
            if w in p["name"].lower() or w in p["model"].lower():
                return p
        return None
    return printers[0] if len(printers) == 1 else None


# ---------------------------------------------------------------- CUPS


def run(cmd, timeout=60):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


CUPS_SOCKET = "/run/cups/cups.sock"

# The stock config makes admin requests (lpadmin) authenticate as a SystemGroup member, which fails in the add-on
# container ("lpadmin: Forbidden"). This CUPS only listens on its own unix socket inside the container (no TCP port,
# so nothing clashes on the host network), so it can allow everything.
CUPSD_CONF = f"""LogLevel warn
Listen {CUPS_SOCKET}
Browsing Off
DefaultAuthType None
WebInterface No
<Location />
  Order allow,deny
  Allow all
</Location>
<Location /admin>
  Order allow,deny
  Allow all
</Location>
<Policy default>
  <Limit All>
    AuthType None
    Order allow,deny
    Allow all
  </Limit>
</Policy>
"""
CUPS_FILES_CONF = "SystemGroup root\n"


def start_cups():
    os.makedirs("/run/cups", exist_ok=True)
    with open("/etc/cups/cupsd.conf", "w") as f:
        f.write(CUPSD_CONF)
    with open("/etc/cups/cups-files.conf", "w") as f:
        f.write(CUPS_FILES_CONF)
    os.environ["CUPS_SERVER"] = CUPS_SOCKET  # lp/lpadmin/lpstat talk to the socket, never localhost:631
    subprocess.Popen(["cupsd", "-f"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        if run(["lpstat", "-r"]).stdout.strip().startswith("scheduler is running"):
            return
        time.sleep(1)
    raise RuntimeError("CUPS did not start")


_configured_uri = None


def ensure_queue(uri):
    """Point the CUPS queue at the printer (driverless). Re-done when the printer's address changes."""
    global _configured_uri
    if _configured_uri == uri:
        return
    res = run(["lpadmin", "-p", QUEUE, "-E", "-v", uri, "-m", "everywhere"], timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"Couldn't set up the printer at {uri}: {(res.stderr or res.stdout).strip()}")
    run(["cupsenable", QUEUE])
    run(["cupsaccept", QUEUE])
    _configured_uri = uri
    log(f"CUPS queue '{QUEUE}' -> {uri}")


def print_pdf(path, title, color=False, quality="normal"):
    """Prints and waits for CUPS to finish. Raises with the reason on failure."""
    run(["cupsenable", QUEUE])  # a previous failure can leave the queue stopped
    mode = "color" if color else "monochrome"  # monochrome = grayscale (IPP print-color-mode)
    res = run(["lp", "-d", QUEUE, "-t", title[:100], "-o", f"print-color-mode={mode}",
               "-o", f"print-quality={QUALITY.get(quality, QUALITY['normal'])}", path])
    m = re.search(r"request id is (\S+)", res.stdout)
    if res.returncode != 0 or not m:
        raise RuntimeError(f"lp failed: {(res.stderr or res.stdout).strip()}")
    job = m.group(1)
    deadline = time.time() + PRINT_TIMEOUT_S
    while time.time() < deadline:
        time.sleep(2)
        pending = run(["lpstat", "-W", "not-completed", "-o", QUEUE]).stdout
        if not re.search(rf"^{re.escape(job)}\s", pending, re.M):
            break
        state = run(["lpstat", "-p", QUEUE, "-l"]).stdout
        if "disabled" in state:
            run(["cancel", job])
            reason = " ".join(state.split("\n")[1:]).strip() or "printer stopped"
            raise RuntimeError(f"Printer stopped: {reason}")
    else:
        run(["cancel", job])
        raise RuntimeError("Timed out waiting for the printer")
    done = run(["lpstat", "-W", "completed", "-o", QUEUE]).stdout
    if not re.search(rf"^{re.escape(job)}\s", done, re.M):
        raise RuntimeError("CUPS dropped the job without completing it")


# ---------------------------------------------------------------- active hours


def parse_active_hours(opts):
    """(start_minute, end_minute, zone) from active_hours like "07:00-19:00", or None to run around the clock."""
    spec = (opts.get("active_hours") or "").strip()
    if not spec:
        return None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", spec)
    if not m:
        log(f"Ignoring active_hours '{spec}': expected HH:MM-HH:MM, e.g. 07:00-19:00")
        return None
    h1, m1, h2, m2 = map(int, m.groups())
    try:
        zone = ZoneInfo(opts.get("timezone") or "America/Los_Angeles")
    except Exception:  # noqa: BLE001 - unknown zone name
        log(f"Unknown timezone '{opts.get('timezone')}', using America/Los_Angeles")
        zone = ZoneInfo("America/Los_Angeles")
    return (h1 * 60 + m1, h2 * 60 + m2, zone)


def within_hours(hours):
    start, end, zone = hours
    now = datetime.now(zone)
    minute = now.hour * 60 + now.minute
    if start <= end:
        return start <= minute < end
    return minute >= start or minute < end  # window crosses midnight, e.g. 22:00-06:00


# ---------------------------------------------------------------- main loop


def main():
    opts = load_options()
    if not opts.get("token"):
        log("Set the token in the add-on Configuration tab (the print server's agent token).")
        while True:
            time.sleep(3600)

    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {opts['token']}"
    api = opts["server_url"] + "/api/print-agent"

    start_cups()
    log(f"Print agent {VERSION} started; server {opts['server_url']}")

    printer = None  # {name, model, uri}
    seen = []
    last_discovery = 0.0
    last_job = time.time()  # start in the fast window, so a job queued while restarting goes out quickly
    last_heartbeat = 0.0
    last_reported = None

    hours = parse_active_hours(opts)
    if hours:
        log(f"Active {opts['active_hours']} ({hours[2].key}); no polling outside those hours")
    sleeping = False

    while True:
        if hours and not within_hours(hours):
            if not sleeping:
                log("Outside active hours - pausing until they start")
                sleeping = True
            time.sleep(60)
            continue
        if sleeping:
            log("Active hours started - polling again")
            sleeping = False
            last_job = time.time()  # poll fast at opening, so anything queued overnight goes out quickly
            last_reported = None  # send a heartbeat straight away

        try:
            if opts.get("printer_url"):
                printer = {"name": opts.get("printer_name") or opts["printer_url"], "model": "", "uri": opts["printer_url"]}
            elif printer is None or time.time() - last_discovery > REDISCOVER_EVERY_S:
                found = discover_printers()
                last_discovery = time.time()
                seen = [p["name"] for p in found]
                chosen = pick_printer(found, opts.get("printer_name"))
                if chosen and (not printer or chosen["uri"] != printer["uri"]):
                    log(f"Using printer: {chosen['name']} ({chosen['model']}) at {chosen['uri']}")
                if not chosen:
                    if not found:
                        log("No printers found on the network.")
                    else:
                        log("Printers found: " + "; ".join(f"{p['name']} ({p['model']}) {p['uri']}" for p in found))
                        log("Set printer_name to one of these." if not opts.get("printer_name")
                            else f"None match printer_name '{opts['printer_name']}'.")
                printer = chosen

            printer_name = printer["name"] if printer else None
            reported = (printer_name, tuple(seen))
            heartbeat = reported != last_reported or time.time() - last_heartbeat >= HEARTBEAT_EVERY_S
            r = session.post(
                api + "/claim",
                json={"version": VERSION, "printer": printer_name, "printers": seen, "heartbeat": heartbeat},
                timeout=30,
            )
            r.raise_for_status()
            if heartbeat:
                last_heartbeat = time.time()
                last_reported = reported
            job = r.json().get("job")
            if not job:
                active = time.time() - last_job < ACTIVE_WINDOW_S
                time.sleep(opts["poll_seconds"] if active else opts.get("idle_poll_seconds") or 30)
                continue

            last_job = time.time()

            log(f"Job {job['id']}: {job['title']}")
            try:
                pdf = requests.get(job["url"], timeout=60)
                pdf.raise_for_status()
                with open(JOB_PDF, "wb") as f:
                    f.write(pdf.content)
                ensure_queue(printer["uri"])
                print_pdf(JOB_PDF, job["title"], bool(opts.get("color")), opts.get("quality") or "draft")
                result = {"status": "printed", "printer": printer["name"]}
                log(f"Job {job['id']} printed")
            except Exception as e:  # noqa: BLE001 - report every failure back to the server
                result = {"status": "failed", "error": str(e)[:900], "printer": printer["name"] if printer else None}
                log(f"Job {job['id']} failed: {e}")
                last_discovery = 0  # the printer may have moved: look again before the next job
            session.post(f"{api}/jobs/{job['id']}", json=result, timeout=30)
        except Exception as e:  # noqa: BLE001 - keep the agent alive through network hiccups
            log(f"Error: {e}")
            time.sleep(15)


if __name__ == "__main__":
    main()
