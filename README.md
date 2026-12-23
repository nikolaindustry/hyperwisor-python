# Hyperwisor for Python

Connect a Raspberry Pi, an industrial PC or a gateway to the
[Hyperwisor](https://www.hyperwisor.com) IoT platform in a few lines.

It speaks the same authenticated channel as the firmware libraries, so a Python
device is a **first-class device** on the platform — not a bridge sitting in
front of one. Same device list, same dashboards, same commands.

### One platform, three clients

| Your hardware | Use |
| --- | --- |
| ESP32, Arduino IDE | [hyperwisor-iot-arduino-library](https://github.com/nikolaindustry/hyperwisor-iot-arduino-library) |
| ESP32, ESP-IDF | [nikolaindustry/hyperwisor](https://components.espressif.com/components/nikolaindustry/hyperwisor) |
| Raspberry Pi, industrial PC, gateway | **this package** |

All three speak HSC v1, so the relay cannot tell them apart. Mix them in one
fleet.

```bash
pip install hyperwisor
```

```python
from hyperwisor import Device

device = Device()          # its id is learned when it is paired

@device.command("PUMP")
def pump(from_id, params):
    # The dashboard sends parameters as STRINGS. Comparing one to a bool
    # silently does nothing, which on screen looks like the control working
    # and the device ignoring it.
    on = str(params.get("state", "")).upper() == "ON"
    print("pump ->", "ON" if on else "OFF")
    device.report("pump", "ON" if on else "OFF")

device.run()
```

`run()` mirrors `begin()` on an ESP32: if the device has never been paired it
opens a pairing window first, then connects.

---

## Pairing

An ESP32 raises its own access point and your phone joins it. Joining that
network *is* the proof you are standing next to the device.

A Pi has no such moment — it sits on the ordinary LAN, where a flatmate, a
guest or anything else on the network could otherwise claim it. So three things
stand in for the access point, and **all three are needed**:

| | |
|---|---|
| **PIN** | six digits the device shows, generated per boot, held in memory only — never written to disk, so a cloned SD card or a photographed label is worthless |
| **Window** | pairing is open for ten minutes from start. Outside it the endpoint is not there at all |
| **Attempts** | five wrong PINs closes the window. Six digits over a LAN is otherwise brute-forced in seconds — this is the part that makes the other two matter |

On first run the device prints:

```
  ┌─ Pair this device ─────────────────────────────
  │  Address : 192.168.1.42:8080
  │  PIN     : 418290
  │  Open for 10 minutes from now.
  └────────────────────────────────────────────────
```

Then, in the Hyperwisor app or from a desktop browser at
`/provision-device`, add the device and give it that address and PIN. The
device saves who it is, hands back its public key, and the platform registers
it.

The **private key never leaves the device** — not during pairing, not over the
network. Only the public half is ever sent.

### The product must be marked `network`

The app only asks for an address and PIN when the product says devices are set
up that way. Set `setup_mode` to `network` on the product; it defaults to `ap`,
which is the access-point flow every ESP32 uses.

---

## What it handles for you

These each cost real debugging on the other clients, so they are built in:

- **The keepalive goes out from this client**, every 20 seconds. A NAT mapping
  is refreshed by *outbound* traffic; frames arriving from the relay do not
  refresh it. A server-side keepalive changes nothing — that was measured.
- **Reconnect backoff is jittered.** Without jitter a fleet that drops together
  comes back together and stampedes the relay.
- **A clean close is still a disconnect.** Treating only errors as a
  disconnect leaves a client that never reconnects after an orderly shutdown.

---

## Reporting values

```python
device.report("tank-level", 61.2)
device.report("pump", "ON")
```

The key is a **signal key** — what the product declares it measures or
controls. The platform matches it against those declarations to know whether
a value is a measurement, a state or a running total, and so how to chart it.

`update_widget()` is the same call under its old name and will keep working.
That name dates from when a value existed only because a dashboard widget
showed it; a machine on a factory floor with no dashboard open is still
reporting a reading. The wire format is identical — only the word changed.

## API

| | |
|---|---|
| `Device(device_id=None, key_file=…, config_file=…)` | id is optional; it is learned at pairing |
| `device.command(name)` | decorator registering a handler, called with `(from_id, params)` |
| `device.report(key, value)` | report one of this device's values |
| `device.update_widget(key, value)` | the old name for `report`. Still works, always will |
| `device.public_key_b64()` | the public half, base64 **raw uncompressed P-256** (65 bytes, `0x04`) |
| `device.paired` | whether this device knows who it is yet |
| `device.pair(port=8080, window_seconds=600)` | open the pairing window and wait |
| `device.run()` | pair if needed, then connect and stay connected |

### A note on the key format

`public_key_b64()` returns the **raw uncompressed point**, not
SubjectPublicKeyInfo. Most libraries hand you SPKI by default, which is 91
bytes — the platform will store it and then every signature check fails, with
nothing saying why. If you produce the key some other way, send the last 65
bytes.

---

## Widget ids are the contract

A value sent to a widget id lands in the widget with that id on the dashboard.
Nothing else connects them, so if you rename one, rename both.

---

## Releasing

Tag it and the workflow does the rest:

```bash
git tag v0.1.0 && git push origin v0.1.0
```

It refuses to run when the tag and `pyproject.toml` disagree — PyPI publishes
the pyproject version, not the tag — and it installs the built wheel into a
clean environment and uses it before publishing, so a package that builds but
cannot be imported never reaches anyone.

Publishing uses **Trusted Publishing**, so there is no API token in this
repository and nothing to leak. One-time setup is in the comments at the top
of `.github/workflows/publish.yml`.

## Status

Early. The handshake, pairing, reconnection and widget updates are tested
against the live relay; this has not yet run a fleet in the field.

Apache-2.0.
