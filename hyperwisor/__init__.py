"""
Hyperwisor device client for Python.

For the things that are not an ESP32: a Raspberry Pi, an industrial PC, a
gateway. It speaks the same HSC v1 handshake the Arduino library and the
ESP-IDF component do, so a Python device is a first-class device on the
relay rather than a bridge in front of one.

    from hyperwisor import Device

    device = Device()                      # id is learned when it is paired

    @device.command("PUMP")
    def pump(from_id, params):
        print("pump ->", params.get("state"))
        device.update_widget("pump", params.get("state"))

    device.run()
"""

from .client import Device, DEFAULT_HOST, KEEPALIVE_SECONDS
from .pairing import Pairing, WINDOW_SECONDS, MAX_ATTEMPTS

__all__ = [
    "Device",
    "Pairing",
    "DEFAULT_HOST",
    "KEEPALIVE_SECONDS",
    "WINDOW_SECONDS",
    "MAX_ATTEMPTS",
]
__version__ = "0.1.3"
