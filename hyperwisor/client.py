"""
Hyperwisor device client for Python.

For things that are not an ESP32: a Raspberry Pi, an industrial PC, a gateway.
It speaks the same HSC v1 handshake the Arduino and ESP-IDF libraries do, so a
Python device is a first-class device on the relay, not a bridge.

    from hyperwisor import Device

    dev = Device(device_id="...", key_file="device.pem")
    print(dev.public_key_b64())          # register this once, see ENROLMENT

    @dev.command("PUMP")
    def pump(from_id, params):
        print("pump ->", params.get("state"))
        dev.update_widget("pump", params.get("state"))

    dev.run()

ENROLMENT
    A device proves who it is by signing a challenge with a P-256 key whose
    public half the platform already knows. An ESP32 gets that registered
    during provisioning, when the phone is on its access point. A Pi has no
    access point and no app flow, so its public key has to be registered some
    other way -- relay-register-device requires a signed-in user, so today that
    means a person doing it from the dashboard. Until that exists, the relay
    answers an unknown key with auth_fail.

THINGS THAT COST DAYS ON THE OTHER CLIENTS, KEPT HERE
  - the keepalive goes OUT from this client every 20s. A NAT mapping is
    refreshed by outbound traffic; frames arriving from the relay do not
    refresh it, which is why a server-side keepalive changes nothing.
  - reconnect backoff is jittered. Without jitter a fleet that drops together
    comes back together and stampedes the relay.
  - a clean close is still a disconnect. Treating only errors as a disconnect
    leaves a client that never reconnects after an orderly shutdown.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import random
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils

import websockets

DEFAULT_HOST = "hyperwisor-realtime-secure.onrender.com"

# The canonical message the relay checks. US is a unit separator, not a pipe:
# it cannot appear in an id, so nothing can be smuggled across a field.
_DOMAIN = "HYPERWISOR-HSC-v1"
_US = "\x1f"

KEEPALIVE_SECONDS = 20
BACKOFF_CEILING = 30.0


class Device:
    def __init__(
        self,
        device_id: str | None = None,
        key_file: str = "hyperwisor-device.pem",
        config_file: str = "hyperwisor-device.json",
        host: str = DEFAULT_HOST,
        secure: bool = True,
    ) -> None:
        # A device that has never been paired has no id yet: it is handed one
        # by the app during pairing, the same way the phone writes one to an
        # ESP32 over its access point.
        self.config_path = Path(config_file)
        self.device_id = device_id or self._load_device_id()
        self.host = host
        self.secure = secure
        self._key_path = Path(key_file)
        self._key = self._load_or_create_key()
        self._handlers: Dict[str, Callable[[str, Dict[str, Any]], None]] = {}
        self._ws = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # The command being handled right now: its correlation id, who to
        # answer, and the answer itself once a handler has given one.
        self._reply_id: str = ""
        self._reply_to: str = ""
        self._reply: Optional[dict] = None
        self._authenticated = False

    # ---- identity ----------------------------------------------------

    def _load_device_id(self) -> str | None:
        try:
            return json.loads(self.config_path.read_text()).get("device_id")
        except Exception:
            return None

    @property
    def paired(self) -> bool:
        return bool(self.device_id)

    def pair(self, port: int = 8080, window_seconds: int = 600) -> bool:
        """Open the pairing window and wait. Returns True once paired."""
        from .pairing import Pairing
        return bool(Pairing(self, self.config_path, port, window_seconds).run())


    def _load_or_create_key(self) -> ec.EllipticCurvePrivateKey:
        if self._key_path.exists():
            return serialization.load_pem_private_key(self._key_path.read_bytes(), password=None)
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        # 0600: the private key is the device's identity. Anything that can
        # read it can be this device.
        fd = os.open(self._key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(pem)
        return key

    def public_key_b64(self) -> str:
        """The public half as the platform wants it: base64 of the RAW
        uncompressed P-256 point -- 65 bytes beginning 0x04.

        NOT SubjectPublicKeyInfo. Most libraries hand you SPKI by default and
        it is 91 bytes; the platform accepts it into the row and then every
        signature check fails, with nothing saying why.
        """
        raw = self._key.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
        assert len(raw) == 65 and raw[0] == 0x04
        return base64.b64encode(raw).decode()

    def _sign(self, nonce: str, ts: str) -> str:
        msg = _US.join([_DOMAIN, "device", self.device_id, self.device_id, nonce, ts])
        digest = hashlib.sha256(msg.encode()).digest()
        der_sig = self._key.sign(digest, ec.ECDSA(asym_utils.Prehashed(hashes.SHA256())))
        # The firmware sends the raw 64-byte r||s pair, not DER.
        r, s = asym_utils.decode_dss_signature(der_sig)
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return base64.b64encode(raw).decode()

    # ---- registration ------------------------------------------------

    def command(self, name: str):
        def deco(fn):
            self._handlers[name] = fn
            return fn
        return deco

    # ---- sending -----------------------------------------------------

    async def _send(self, obj: dict) -> None:
        if self._ws is None:
            return
        await self._ws.send(json.dumps(obj))

    def report(self, key: str, value: Any) -> None:
        """
        Report one of this device's values to the platform.

        `key` is a signal key -- what the product declares it measures or
        controls. The platform matches it against the product's declared
        signals to know whether this is a measurement, a state or a running
        total, and therefore how to chart and aggregate it.

        Safe to call from any thread, and safe to call before the device is
        connected: a reading taken while the link is down is dropped, not
        queued. A value from thirty seconds ago is worse than no value,
        because it would be shown as current.

            device.report("tank-level", 61.2)
            device.report("pump", "ON")
        """
        self._send_value(key, value)

    def update_widget(self, widget_id: str, value: Any) -> None:
        """
        Report a value. Kept for compatibility -- prefer `report()`.

        The name dates from when a value existed only because a dashboard
        widget displayed it. A device on a factory floor with no dashboard
        open is still reporting a reading, so the name says the wrong thing.
        The wire format is identical and this will keep working; it is the
        word that changed, not the behaviour.
        """
        self._send_value(widget_id, value)

    def _send_value(self, key: str, value: Any) -> None:
        """The one implementation behind both names, so they cannot drift."""
        frame = {
            "type": "message",
            "targetId": self.device_id,
            # The wire key stays widgetId. Renaming it would break every
            # device in the field and every reader on the platform,
            # which is a high price for a nicer word.
            "payload": {"widgetId": key, "value": value},
        }
        loop = self._loop
        if loop is None or loop.is_closed():
            return                      # not connected yet; nothing to do
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            loop.create_task(self._send(frame))     # already on the loop
        else:
            asyncio.run_coroutine_threadsafe(self._send(frame), loop)

    # ---- answering a command -----------------------------------------
    #
    # This client answered nothing. A command arrived, the handler ran, and
    # the platform learned whether the frame had been delivered -- never
    # whether the machine did the thing. Survivable for a person, who can look
    # at the pump. Not survivable for a rule, and the single reason an AI
    # cannot operate this platform: an agent that cannot hear back is guessing
    # about hardware.
    #
    # Contract: Hyperwisor-v4/docs/signals-v1-spec.md section 4.
    #
    # Call one of these from inside a command handler. If a handler calls
    # none, the client acknowledges once the payload is processed, so silence
    # is impossible -- including from a script that never thought about
    # replying. That automatic answer is marked `auto`, because all it attests
    # is that the device received the command and did not object, which is a
    # different fact from the device reporting its state.
    #
    # The reply is recorded here and sent by the dispatcher once the handler
    # returns. That makes "the first answer wins" exact, and keeps the send
    # ordered after whatever the handler did to the hardware -- so a reply can
    # never claim a state the device has not reached yet.

    def reply_ok(self, state: Optional[dict] = None) -> None:
        """
        Done -- and, if you pass `state`, what the signals now read.

            device.reply_ok({"pump": "ON"})

        Spec R4: the reply carries resulting state, so the caller can verify
        its own work rather than assume it.
        """
        body = {"result": "ok"}
        if state:
            body["state"] = state
        self._record_reply(body)

    def reply_error(self, code: str, reason: str) -> None:
        """
        Refused. `reason` is shown to a person, so write it for one:
        "dry-run lock is set" beats "ERR_017".
        """
        self._record_reply({"result": "error", "code": code, "reason": reason})

    def reply_accepted(self, handle: str, eta_s: int = 0) -> None:
        """
        Started, and it takes a while -- a tank fill, a firmware update.

        Not optional politeness. Without it the caller sees a timeout, assumes
        failure and retries, which on a pump means starting it twice.
        """
        body = {"result": "accepted", "handle": handle}
        if eta_s:
            body["eta_s"] = eta_s
        self._record_reply(body)

    @property
    def reply_expected(self) -> bool:
        """
        Whether the command in hand asked to be answered. False for a caller
        that set no id: there is nothing to correlate a reply with.
        """
        return bool(self._reply_id) and self._reply is None

    def _record_reply(self, body: dict) -> None:
        if not self._reply_id or self._reply is not None:
            return                      # nothing to answer, or already answered
        self._reply = body

    # ---- the connection ----------------------------------------------

    @property
    def url(self) -> str:
        # Without this an unpaired device dials the relay as id=None, which
        # the relay answers with auth_fail "lookup failed" — a message that
        # sounds like a server problem rather than "this device has no id".
        if not self.device_id:
            raise RuntimeError(
                "This device has not been paired yet, so it has no id. "
                "Call run(), which opens the pairing window first."
            )
        scheme = "wss" if self.secure else "ws"
        return f"{scheme}://{self.host}/?id={self.device_id}"

    async def _keepalive(self) -> None:
        # Outbound, from this client. See the module docstring.
        while True:
            await asyncio.sleep(KEEPALIVE_SECONDS)
            try:
                await self._ws.ping()
            except Exception:
                return

    async def _handle(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        kind = msg.get("type")

        if kind == "challenge":
            nonce = msg.get("nonce", "")
            ts = msg.get("ts", "")
            ts = f"{ts:.0f}" if isinstance(ts, (int, float)) else str(ts)
            await self._send({
                "hsc": "1",
                "type": "auth",
                "deviceId": self.device_id,
                "sig": self._sign(nonce, ts),
            })
            return

        if kind == "auth_ok":
            self._authenticated = True
            print("[hsc] authenticated")
            return

        if kind == "auth_fail":
            print("[hsc] refused:", msg.get("reason") or msg.get("error") or msg)
            return

        payload = msg.get("payload") or {}

        # Who to answer, and what to call the answer. A caller that wants to
        # hear back puts an id on the payload; one that does not gets the old
        # silent behaviour, unchanged.
        self._reply_id = str(payload.get("id") or "")
        self._reply_to = msg.get("from", "")
        self._reply = None

        for cmd in payload.get("commands") or []:
            fn = self._handlers.get(cmd.get("command"))
            if not fn:
                continue
            for action in cmd.get("actions") or []:
                # The dashboard sends parameters as strings. Comparing one to a
                # bool silently does nothing, which reads on screen as the
                # control working and the device ignoring it.
                try:
                    fn(msg.get("from", ""), action.get("params") or {})
                except Exception as e:
                    # A handler that raised did not do the thing, and the
                    # caller is entitled to know that rather than wait out a
                    # timeout and be left guessing. The message is the
                    # exception's own, because a generic "handler failed"
                    # tells a person nothing they can act on.
                    print(f"[hsc] handler for {cmd.get('command')!r} raised: {e}")
                    self._record_reply({
                        "result": "error",
                        "code": "handler_failed",
                        "reason": str(e) or e.__class__.__name__,
                    })

        if self._reply_id:
            # Spec R1: every command replies. A handler that answered has set
            # self._reply; one that did not gets this, so a script that never
            # thought about replying is still not silent. Marked `auto` so a
            # caller can tell "the device confirmed, and here is the state"
            # from "the device received it and did not object".
            body = self._reply or {"result": "ok", "auto": True}
            await self._send({
                "type": "message",
                "targetId": self._reply_to,
                "payload": {"hyperwisor": "1", "id": self._reply_id, **body},
            })

        self._reply_id = ""
        self._reply_to = ""
        self._reply = None

    async def _once(self) -> None:
        async with websockets.connect(self.url, open_timeout=20) as ws:
            self._ws = ws
            self._authenticated = False
            ka = asyncio.create_task(self._keepalive())
            try:
                async for raw in ws:
                    await self._handle(raw)
            finally:
                ka.cancel()
                self._ws = None

    async def _forever(self) -> None:
        # Remember the loop so update_widget can be called from an ordinary
        # thread. On a Pi the control loop is almost always a thread --
        # reading a sensor is blocking work -- so that is the normal case,
        # not an edge one.
        self._loop = asyncio.get_running_loop()
        delay = 1.0
        while True:
            try:
                await self._once()
                # A clean close is still a disconnect: fall through and retry.
                print("[hsc] closed")
            except Exception as exc:
                print("[hsc] connection failed:", exc)
            # Jitter, so a fleet that drops together does not return together.
            wait = delay / 2 + random.random() * delay
            await asyncio.sleep(wait)
            delay = min(delay * 2, BACKOFF_CEILING)

    def run(self, pair_port: int = 8080) -> None:
        """Connect. If this device has never been paired, pair first.

        Mirrors the ESP32: begin() raises the access point when there are no
        credentials, and connects when there are. Here the access point is a
        pairing window on the LAN instead.
        """
        if not self.paired:
            print("[hsc] not paired yet — opening the pairing window")
            if not self.pair(port=pair_port):
                print("[hsc] not paired; nothing to connect as")
                return
        asyncio.run(self._forever())
