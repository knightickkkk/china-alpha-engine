"""Local WorldQuant BRAIN simulation and Excel runner."""

import getpass
import errno
import ipaddress
import subprocess
import hashlib
import json
import logging
import os
import sqlite3
import time
import webbrowser
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from urllib.parse import urljoin, urlsplit

import requests

DEFAULT_CONFIG = {
    "defaults": {
        "instrumentType": "EQUITY",
        "language": "FASTEXPR",
        "delay": 1,
        "decay": 4,
        "neutralization": "SUBINDUSTRY",
        "truncation": 0.08,
        "pasteurization": "ON",
        "nanHandling": "OFF",
        "unitHandling": "VERIFY",
        "visualization": False,
        "testPeriod": "P0Y0M0D",
    }
}
API = "https://api.worldquantbrain.com"


def require_success(response, step):
    if not 200 <= response.status_code < 300:
        raise ValueError(f"{step} returned HTTP {response.status_code}.")


class Rejected(Exception):
    """A definitive rejection of a field, simulation request or expression."""


class Deferred(Exception):
    """Polling can be resumed later."""


def pause_seconds(header):
    if not header:
        return 3
    try:
        return max(1, float(header))
    except ValueError:
        return max(
            1,
            (
                parsedate_to_datetime(header) - datetime.now(timezone.utc)
            ).total_seconds(),
        )


class PollUnavailable(Exception):
    def __init__(self, status, retry_after):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"Simulation result HTTP {status}")


class LaunchLimited(Deferred):
    def __init__(self, delay):
        self.delay = delay
        super().__init__("BRAIN asked the launcher to wait")


class LaunchPacer:
    """Used by the single launcher. Pollers never wait on launch backoff."""

    def __init__(self, ceiling):
        self.ceiling = self.limit = ceiling
        self.next_request = self.next_probe = 0
        self.backoff = 3

    def available(self, active):
        now = time.monotonic()
        if now < self.next_request:
            return False
        return active < self.limit or (
            self.limit <= active < self.ceiling and now >= self.next_probe
        )

    def limited(self, active, retry_after):
        delay = max(self.backoff, retry_after)
        self.limit = max(1, min(self.ceiling, active))
        self.next_request = time.monotonic() + delay
        self.next_probe = self.next_request + 60
        self.backoff = min(60, self.backoff * 2)
        return delay

    def accepted(self, active):
        if active >= self.limit:
            self.next_probe = time.monotonic() + 60
        self.limit = min(self.ceiling, max(self.limit, active + 1))
        self.next_request = time.monotonic() + 1
        self.backoff = 3


FIELD_SEARCH_WINDOW = 100
FIELD_PAGE_SIZE = 50


class Brain:
    def __init__(self, session):
        self.session = session
        self.fields = {}

    def pause(self, seconds):
        if isinstance(self.session, BrainSession):
            self.session.login.stop.wait(seconds)
            self.session.login.ensure_running()
        else:
            time.sleep(seconds)

    def read(self, path, *, method="GET", params=None):
        end = time.monotonic() + (1800 if path.startswith("/simulations/") else 600)
        while True:
            r = self.session.request(
                method,
                urljoin(API, path),
                params=params,
                timeout=45,
                allow_redirects=False,
            )
            if (
                method == "GET"
                and path.startswith("/simulations/")
                and r.status_code in (404, 500)
            ):
                raise PollUnavailable(
                    r.status_code, pause_seconds(r.headers.get("Retry-After"))
                )
            if (
                path.startswith("/simulations/")
                and r.status_code in (200, 202)
                and r.content.strip()
            ):
                data = r.json()
                if data.get("alpha") or data.get("status") in (
                    "ERROR",
                    "FAIL",
                    "CANCELLED",
                ):
                    return data
            if r.status_code not in (202, 429, 502, 503, 504) and not (
                r.ok and r.headers.get("Retry-After")
            ):
                if path == "/data-fields" and r.status_code in (400, 422):
                    raise Rejected(
                        f"Field catalog rejected the requested scope: {r.text[:500]}"
                    )
                if not 200 <= r.status_code < 300:
                    raise RuntimeError(
                        f"{method} {urlsplit(path).path}: HTTP {r.status_code}"
                    )
                return r.json() if r.content.strip() else {}
            delay = pause_seconds(r.headers.get("Retry-After"))
            if time.monotonic() + delay >= end:
                raise Deferred("Server still busy. Resume later.")
            self.pause(delay)

    def verify_fields(self, settings, fields):
        scope = {
            k: settings[k] for k in ("instrumentType", "region", "universe", "delay")
        }
        for field in fields:
            key = (*scope.values(), field)
            if key not in self.fields:
                page = 0
                while True:
                    data = self.read(
                        "/data-fields",
                        params={
                            **scope,
                            "search": field,
                            "limit": min(FIELD_PAGE_SIZE, FIELD_SEARCH_WINDOW - page),
                            "offset": page,
                        },
                    )
                    if not isinstance(data.get("results"), list):
                        raise RuntimeError("Unrecognized data-fields response.")
                    items = data["results"]
                    if any(item.get("id") == field for item in items):
                        self.fields[key] = True
                        break
                    page += len(items)
                    if page >= FIELD_SEARCH_WINDOW and page < data.get("count", page):
                        # Search results are capped. Let BRAIN validate the exact field at launch.
                        break
                    if not items or page >= data.get("count", page):
                        self.fields[key] = False
                        break
            if self.fields.get(key) is False:
                raise Rejected(f"Field {field} unavailable for {scope}")

    def start(self, payload):
        r = self.session.post(
            API + "/simulations", json=payload, timeout=45, allow_redirects=False
        )
        if r.status_code == 429:
            raise LaunchLimited(pause_seconds(r.headers.get("Retry-After")))
        if r.status_code in (400, 422):
            raise Rejected(f"Simulation settings/expression rejected: {r.text[:1000]}")
        if r.status_code in (401, 403):
            raise PermissionError(
                f"Simulation access HTTP {r.status_code}. Check your login and permissions."
            )
        loc = urlsplit(urljoin(API + "/simulations", r.headers.get("Location", "")))
        if (
            r.status_code not in (200, 201, 202)
            or loc.scheme != "https"
            or loc.netloc != urlsplit(API).netloc
            or not loc.path.startswith("/simulations/")
        ):
            raise RuntimeError(f"Unconfirmed launch (HTTP {r.status_code}).")
        self.launch_headers = {
            k.lower(): v
            for k, v in r.headers.items()
            if k.lower().startswith("x-ratelimit")
        }
        return loc.path

    def finish(self, path):
        end = time.monotonic() + 1800
        while time.monotonic() < end:
            data = self.read(path)
            if data.get("alpha"):
                return data["alpha"]
            if data.get("status") in ("ERROR", "FAIL", "CANCELLED"):
                raise Rejected(str(data.get("message") or data["status"]))
            self.pause(3)
        raise Deferred("Simulation is still running. Use resume.")


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class Ledger:
    def __init__(self, folder):
        folder.mkdir(exist_ok=True, parents=True)
        self.db = sqlite3.connect(folder / "china_research.db", timeout=60)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS runs (key TEXT PRIMARY KEY, record TEXT NOT NULL)"
        )

        with self.db:
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS states ON runs(json_extract(record,'$.state'))"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS qip_requests (key TEXT PRIMARY KEY)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS completions (seq INTEGER PRIMARY KEY, key TEXT UNIQUE)"
            )

    def count_state(self, state):
        return self.db.execute(
            "SELECT count(*) FROM runs WHERE json_extract(record,'$.state')=?", (state,)
        ).fetchone()[0]

    def rows(self):
        return {
            key: json.loads(data)
            for key, data in self.db.execute(
                "SELECT key,record FROM runs ORDER BY rowid"
            )
        }

    def save(self, row):
        row["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.db:
            if row.get("alpha"):
                self.db.execute(
                    "INSERT OR IGNORE INTO completions(key) VALUES (?)", (row["key"],)
                )
            self.db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?,?)",
                (row["key"], json.dumps(row)),
            )


def simulate(brain, ledger, row, *, launch_only=False):
    try:
        if not row.get("location") and not row.get("alpha"):
            if not row.get("catalog_verified"):
                brain.verify_fields(row["payload"]["settings"], row["fields"])
            row["state"] = "Launch unconfirmed"
            ledger.save(row)
            try:
                row["location"] = brain.start(row["payload"])
                row["launch_headers"] = getattr(brain, "launch_headers", {})
            except (Deferred, PermissionError):
                row["state"] = "Ready"
                ledger.save(row)
                raise
            logging.getLogger("overnight").info("BRAIN accepted %s", row["key"][:10])
            row["launch_utc"] = datetime.now(timezone.utc).isoformat()
            row["state"] = "Simulating"
            ledger.save(row)
        if launch_only:
            return
        if not row.get("alpha"):
            try:
                row["alpha"] = brain.finish(row["location"])
            except PollUnavailable as exc:
                failures = row.get("poll_failures", 0) + 1
                delay = min(3600, 30 * 2 ** min(failures - 1, 7))
                if failures >= 3:
                    row["state"] = "Result unavailable"
                    delay = max(900, delay)
                delay = max(delay, exc.retry_after)
                row.update(
                    poll_failures=failures,
                    poll_after=time.time() + delay,
                    note=f"Result HTTP {exc.status} on poll {failures}. Retry in {delay:g}s.",
                )
                ledger.save(row)
                logging.getLogger("overnight").warning(
                    "%s %s", row["key"][:10], row["note"]
                )
                return
            if row.pop("poll_failures", None):
                row.pop("poll_after", None)
                row.pop("note", None)
            logging.getLogger("overnight").info("BRAIN completed %s", row["key"][:10])
            row["completed_utc"] = datetime.now(timezone.utc).isoformat()
            row["state"] = "Checking"
            ledger.save(row)
    except Rejected as exc:
        row.update(state="Rejected", status="REPAIR", note=str(exc))
        ledger.save(row)


import secrets
import threading
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = "BrainResearchV4"


def credential(name, value=None):
    import keyring

    if value is not None:
        keyring.set_password(APP, name, value)
    return os.getenv(name.upper() + "_API_KEY") or keyring.get_password(APP, name)


def notify(cfg, title, message, click=None):
    headers = {"Title": title}
    if cfg.get("alert_mode") == "free":
        if title in ("New BRAIN alpha", "BRAIN checks passed"):
            message = "See the results workbook on your laptop."
            click = None
    else:
        headers.update({"Authorization": "Bearer " + credential("ntfy"), "Cache": "no"})
    if click:
        headers["Click"] = click
    r = requests.post(
        "https://ntfy.sh/" + cfg["topic"],
        headers=headers,
        data=message.encode(),
        timeout=20,
        allow_redirects=False,
    )
    if not 200 <= r.status_code < 300:
        raise RuntimeError(f"ntfy HTTP {r.status_code}")


def relay_server(cfg, handler):
    """Keep the saved binding when available. Never fall back to a LAN or wildcard address."""
    try:
        return ThreadingHTTPServer((cfg["relay_host"], 8765), handler)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 10049 and exc.errno not in (
            10049,
            errno.EADDRNOTAVAIL,
        ):
            raise
    try:
        cli = os.path.join(
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            "Tailscale",
            "tailscale.exe",
        )
        if not os.path.isfile(cli):
            cli = "tailscale"
        status = json.loads(
            subprocess.check_output(
                [cli, "status", "--json"], timeout=8, stderr=subprocess.DEVNULL
            )
        )
        if status.get("BackendState") != "Running":
            raise ValueError("Tailscale is offline")
        net = ipaddress.ip_network("100.64.0.0/10")
        host = next(
            x for x in status["Self"]["TailscaleIPs"] if ipaddress.ip_address(x) in net
        )
        if host == cfg["relay_phone"]:
            raise ValueError("Saved phone IP belongs to this laptop")
        server = ThreadingHTTPServer((host, 8765), handler)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        StopIteration,
        subprocess.SubprocessError,
    ) as error:
        raise RuntimeError(
            "Saved relay address unavailable. Connect Tailscale on this laptop, "
            "check 'tailscale ip -4' and verify the saved phone IP, then retry .\\start.cmd phone."
        ) from error
    print(
        "Using current laptop Tailscale address for this relay. Saved settings unchanged."
    )
    return server


@contextmanager
def phone_relay(cfg, destination=None):
    """Serve one temporary link, bound to the laptop VPN IP and restricted to the phone."""
    path = "/" + secrets.token_urlsafe(24)
    opened = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        timeout = 15

        def handle(self):
            try:
                super().handle()
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                # The phone closed this socket. A new tap uses a separate connection.
                return

        def do_GET(self):
            if self.client_address[0] != cfg["relay_phone"] or self.path != path:
                self.send_error(404)
                return
            self.send_response(302 if destination else 200)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            if destination:
                self.send_header("Location", destination)
            self.end_headers()
            if not destination:
                self.wfile.write(b"Phone connection works. You can return to ntfy.")
            opened.set()

        def log_message(self, *args):
            pass

    with relay_server(cfg, Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://{server.server_address[0]}:8765{path}", opened
        finally:
            server.shutdown()
            thread.join()


VERIFY_SECONDS = 600


class LoginStopped(PermissionError):
    """A new login must be started manually."""


class Login:
    def __init__(self, cfg):
        self.cfg = cfg
        self.user = input("BRAIN email: ").strip()
        self.password = getpass.getpass("BRAIN password (in memory only): ")
        self.lock = Lock()
        self.stop = threading.Event()
        self.verifying = threading.Event()
        self.last_success = None
        self.version = 0
        self.expires = 0
        self.cookies = requests.cookies.RequestsCookieJar()

    def renew(self, version):
        with self.lock:
            self.ensure_running()
            if version != self.version:
                return
            try:
                if self.last_success is not None and time.monotonic() - self.last_success < 60:
                    raise LoginStopped("Session rejected within 60s of sign-in.")
                self._authenticate()
                self.last_success = time.monotonic()
            except Exception as exc:
                if self.verifying.is_set():
                    self.stop.set()
                    print(
                        "BRAIN verification incomplete. Stopping without another notification.",
                        flush=True,
                    )
                    raise LoginStopped(
                        "Restart manually when ready to verify."
                    ) from exc
                self.stop.set()
                reason = str(exc) if isinstance(exc, (LoginStopped, PermissionError)) else type(exc).__name__
                message = f"BRAIN sign-in stopped. {reason} No automatic retry."
                if version:
                    print(message, flush=True)
                raise LoginStopped(message) from None
            finally:
                self.verifying.clear()

    def ensure_running(self):
        if self.stop.is_set():
            raise LoginStopped("BRAIN login stopped.")

    def _authenticate(self):
        with requests.Session() as s, ExitStack() as temporary:
            auth = (self.user, self.password)
            r = s.post(
                API + "/authentication",
                auth=auth,
                timeout=40,
                allow_redirects=False,
            )
            self.ensure_running()
            if r.status_code == 429:
                header = r.headers.get("Retry-After")
                hint = "BRAIN provided no usable retry time."
                if header:
                    try:
                        delay = pause_seconds(header)
                        hint = f"Wait at least {delay:.0f}s before restarting."
                    except (ValueError, TypeError, OverflowError):
                        pass
                raise LoginStopped(f"HTTP 429 (rate limited). {hint}")
            if (
                r.status_code == 401
                and "persona" in r.headers.get("WWW-Authenticate", "").lower()
            ):
                url = urljoin(r.url, r.headers.get("Location", ""))
                if (
                    not r.headers.get("Location")
                    or urlsplit(url).scheme != "https"
                    or urlsplit(url).netloc != urlsplit(API).netloc
                ):
                    raise ValueError("Unexpected BRAIN verification destination.")
                self.verifying.set()
                if self.cfg.get("alert_mode") == "free":
                    click, _ = temporary.enter_context(phone_relay(self.cfg, url))
                    notify(
                        self.cfg,
                        "BRAIN verification",
                        "With Tailscale connected, tap to verify.",
                        click,
                    )
                elif self.cfg["phone_links"]:
                    notify(
                        self.cfg,
                        "BRAIN verification",
                        "Tap to complete the new identity check.",
                        url,
                    )
                else:
                    notify(
                        self.cfg,
                        "BRAIN verification",
                        "Verification is needed on the laptop.",
                    )
                    webbrowser.open(url)
                deadline = time.monotonic() + VERIFY_SECONDS
                delay = 5
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LoginStopped("Verification timed out")
                    self.stop.wait(min(delay, remaining))
                    self.ensure_running()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LoginStopped("Verification timed out")
                    delay = 5
                    try:
                        r = s.post(
                            url,
                            auth=auth,
                            timeout=min(30, remaining),
                            allow_redirects=False,
                        )
                    except (requests.Timeout, requests.ConnectionError):
                        continue
                    if r.status_code in (200, 201):
                        break
                    if r.status_code not in (202, 401, 403, 429, 500, 502, 503, 504):
                        break
                    if r.status_code == 429:
                        delay = max(5, pause_seconds(r.headers.get("Retry-After")))
            if r.status_code not in (200, 201):
                raise PermissionError(f"BRAIN sign-in HTTP {r.status_code}.")
            self.cookies = s.cookies.copy()
            expiries = [
                c.expires for c in self.cookies if c.expires and c.expires > time.time()
            ]
            try:
                ttl = r.json()["token"]["expiry"]
            except (ValueError, KeyError, TypeError):
                ttl = None
            if isinstance(ttl, (int, float)) and 0 < ttl <= 86400:
                expiries.append(time.time() + ttl)
            self.expires = min(expiries, default=0)
            self.version += 1
            print("BRAIN session renewed.", flush=True)


class BrainSession:
    """Per-request cookie snapshot, one shared refresh on definite unauthorized responses."""

    def __init__(self, login):
        self.login = login

    def request(self, method, url, **kwargs):
        if (
            urlsplit(url).netloc != urlsplit(API).netloc
            or urlsplit(url).scheme != "https"
        ):
            raise ValueError("Unexpected BRAIN URL.")
        for attempt in range(2):
            with self.login.lock:
                self.login.ensure_running()
                version = self.login.version
                cookies = self.login.cookies.copy()
            r = requests.request(method, url, cookies=cookies, **kwargs)
            if r.status_code != 401 or attempt:
                return r
            self.login.renew(version)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


def claim_work(db, role, claims, retry_at, parallel):
    now = time.monotonic()
    if role == "simulate":
        states = ["Simulating"]
    elif role == "recover":
        states = ["Result unavailable"]
    elif role == "launch":
        states = ["Ready"]
    elif role == "review":
        states = ["Review queued"]
    else:
        states = ["Checking", "Pending checks"]
    placeholders = ",".join("?" for _ in states)
    priority = (
        "CASE WHEN EXISTS(SELECT 1 FROM qip_requests q WHERE q.key=runs.key) THEN 0 ELSE 1 END,"
        if role == "launch"
        else ""
    )
    query = f"""SELECT key,record FROM runs WHERE json_extract(record,'$.state') IN ({placeholders})
               AND COALESCE(json_extract(record,'$.poll_after'),0)<=?
               ORDER BY {priority} CASE json_extract(record,'$.state') WHEN 'Simulating' THEN 0 WHEN 'Checking' THEN 0 ELSE 1 END,rowid"""
    for key, record in db.db.execute(query, [*states, time.time()]):
        if key not in claims and now >= retry_at.get(key, 0):
            return json.loads(record)
