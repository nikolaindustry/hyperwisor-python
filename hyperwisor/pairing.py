"""
Pairing for a device that is already on the network.

An ESP32 raises its own access point and the phone joins it, which is itself
the proof you are standing next to the device. A Raspberry Pi, an industrial
PC or a gateway has no such moment: it sits on the ordinary LAN, where a
flatmate, a guest or anything else already on the network could otherwise bind
it to their own account.

So three things stand in for the access point, and all three are needed:

  the PIN       six digits the device shows and the app must send back. It is
                generated per boot, held in memory only, and never written to
                disk — so a cloned SD card or a photographed label is worthless.

  the window    pairing is open for ten minutes from start. Outside it the
                endpoint is simply not there, so a device that has been sitting
                on a network for a year has no surface at all.

  the attempts  five wrong PINs closes the window. Six digits over a LAN is
                otherwise brute-forced in seconds, which is the part people
                leave out, and it is the part that makes the other two matter.

The response deliberately matches what the ESP32 returns, because the app
parses both with the same regex: it looks for `public_key=` and `device_id=`
anywhere in the body.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

WINDOW_SECONDS = 600
MAX_ATTEMPTS = 5
DEFAULT_PORT = 8080


def _return_ok(url: str) -> bool:
    """Where the device is willing to send the browser back to.

    https only -- otherwise this is an open redirect that anyone on the LAN
    could point anywhere. http is allowed for localhost alone, because a
    developer running the app on their own machine has no https origin and
    browsers already treat localhost as a secure context.
    """
    try:
        u = urllib.parse.urlparse(url)
    except Exception:
        return False
    if u.scheme == "https":
        return True
    host = (u.hostname or "").lower()
    return u.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")


def lan_address() -> str:
    """This machine's address on the LAN, as the phone would reach it.

    Connecting a UDP socket sends nothing, but makes the OS choose the route
    it would actually use — which beats gethostbyname(), that often answers
    127.0.0.1 on a Linux box with a sensible /etc/hosts.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


class Pairing:
    def __init__(self, device, config_path: Path, port: int = DEFAULT_PORT,
                 window_seconds: int = WINDOW_SECONDS) -> None:
        self.device = device
        self.config_path = Path(config_path)
        self.port = port
        self.window_seconds = window_seconds
        self.pin = f"{secrets.randbelow(1_000_000):06d}"
        self.attempts = 0
        self.opened_at = 0.0
        self.closed = False
        self.result: Optional[dict] = None
        self._done = threading.Event()

    # ---- the window ---------------------------------------------------

    @property
    def open(self) -> bool:
        if self.closed:
            return False
        return (time.time() - self.opened_at) < self.window_seconds

    def close(self, why: str) -> None:
        if not self.closed:
            self.closed = True
            print(f"[pair] closed: {why}")
        self._done.set()

    def check_pin(self, given: str) -> bool:
        # Constant-time, so the comparison cannot be walked digit by digit.
        if hmac.compare_digest(str(given or ""), self.pin):
            return True
        self.attempts += 1
        left = MAX_ATTEMPTS - self.attempts
        if left <= 0:
            self.close("too many wrong PINs")
        else:
            print(f"[pair] wrong PIN ({left} attempt{'s' if left != 1 else ''} left)")
        return False

    # ---- what provisioning actually does ------------------------------

    def accept(self, target_id: str, user_id: Optional[str]) -> dict:
        """Save who this device is, and hand back its public key."""
        cfg = {"device_id": target_id, "user_id": user_id}
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2))
        os.replace(tmp, self.config_path)      # atomic: never a half-written config
        self.result = cfg
        self.device.device_id = target_id
        self.close("paired")
        return cfg

    # ---- serving ------------------------------------------------------

    def run(self) -> dict:
        """Open the window and block until paired, or until it closes."""
        self.opened_at = time.time()
        pairing = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # quiet; we print what matters ourselves
                pass

            def _send(self, code: int, body: str, ctype="text/html; charset=utf-8"):
                raw = body.encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                # The app reaches this from a WebView, so it is a cross origin.
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(raw)

            def do_OPTIONS(self):
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "*")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                url = urllib.parse.urlparse(self.path)
                q = urllib.parse.parse_qs(url.query)
                one = lambda k: (q.get(k) or [""])[0]

                if url.path not in ("/api/provision", "/"):
                    return self._send(404, "not found")

                if url.path == "/":
                    # Something to look at if a person opens it in a browser.
                    state = "open" if pairing.open else "closed"
                    return self._send(200,
                        f"<h1>{'Ready to pair' if pairing.open else 'Pairing closed'}</h1>"
                        f"<p>Pairing is {state}. Restart the service to open it again.</p>")

                # The window first: outside it there is nothing here at all.
                if not pairing.open:
                    return self._send(403,
                        "<h1>Pairing is closed</h1><p>Restart the device to open it again.</p>")

                if not pairing.check_pin(one("pin")):
                    return self._send(401, "<h1>Wrong PIN</h1>")

                target_id = one("target_id") or one("device_id")
                if not target_id:
                    return self._send(400, "<h1>target_id is required</h1>")

                cfg = pairing.accept(target_id, one("user_id") or None)
                pub = urllib.parse.quote(pairing.device.public_key_b64(), safe="")

                # Set up from a desktop browser: it cannot fetch() us, because
                # an HTTPS page may not call a plain-HTTP origin and no CA will
                # certify 192.168.x.x. A top-level navigation is allowed though,
                # so the browser comes here and we send it back with the key.
                #
                # https only, or this is an open redirect.
                back = one("return_to")
                if back and _return_ok(back):
                    sep = "&" if "?" in back else "?"
                    target = (f"{back}{sep}status=success&public_key={pub}"
                              f"&device_id={urllib.parse.quote(cfg['device_id'], safe='')}")
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if back:
                    print(f"[pair] refused return_to (not https): {back[:60]}")

                # Same shape the ESP32 returns: the app looks for public_key=
                # and device_id= anywhere in the body, so the link carries both.
                return self._send(200,
                    "<h1>Device paired</h1>"
                    "<p>You can go back to the app.</p>"
                    f'<a href="hyperwisor://provisioning?status=success'
                    f'&public_key={pub}&device_id={urllib.parse.quote(cfg["device_id"], safe="")}">'
                    "Return to App</a>")

        server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        addr = lan_address()
        mins = self.window_seconds // 60
        print()
        print("  ┌─ Pair this device ─────────────────────────────")
        print(f"  │  Address : {addr}:{self.port}")
        print(f"  │  PIN     : {self.pin}")
        print(f"  │  Open for {mins} minutes from now.")
        print("  └────────────────────────────────────────────────")
        print()

        # Wake up when paired, when the attempts run out, or when time is up.
        self._done.wait(timeout=self.window_seconds)
        if not self.result:
            self.close("window expired")
        server.shutdown()
        return self.result or {}
