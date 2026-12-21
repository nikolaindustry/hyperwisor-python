"""
Overhead water tank controller, Python edition.

The same product as the WaterTankController example in the Arduino library,
on a Pi instead of an ESP32 — which is the point: the level and flow come
from whatever hardware you have, and the platform cannot tell the difference.

    pip install hyperwisor
    python water_tank.py

On first run it prints an address and a PIN. Add the device in the app or at
/provision-device on a desktop, give it those, and it comes online.
"""

import random
import threading
import time

from hyperwisor import Device

device = Device(key_file="tank.pem", config_file="tank.json")

# Widget ids are the contract with the dashboard. Rename one, rename both.
W_LEVEL = "tank-level"
W_FLOW = "flow-rate"
W_STATE = "pump-state"
W_PUMP = "pump"
W_AUTO = "auto-fill"
W_TODAY = "today-runtime"

LOW_PCT, FULL_PCT = 25, 95

state = {"level": 62.0, "flow": 0.0, "pump": False, "auto": True,
         "dry_lock": False, "ran_today_s": 0.0, "started": None, "dry_since": None}


@device.command("PUMP")
def pump(from_id, params):
    # The dashboard sends "ON"/"OFF" as a STRING. Comparing to a bool here
    # quietly does nothing, which reads on screen as the switch working and
    # the device ignoring it.
    on = str(params.get("state", "")).upper() == "ON"
    state["auto"] = False
    start_pump("asked from the dashboard") if on else stop_pump("asked from the dashboard")
    report()


@device.command("AUTO")
def auto(from_id, params):
    state["auto"] = str(params.get("state", "")).upper() == "ON"
    report()


@device.command("RESET_LOCK")
def reset_lock(from_id, params):
    state["dry_lock"] = False
    print("dry-run lock cleared by hand")
    report()


def start_pump(why: str) -> None:
    if state["pump"]:
        return
    if state["dry_lock"]:
        print("pump refused: dry-run lock is set")
        return
    state.update(pump=True, started=time.time(), dry_since=time.time())
    print("pump on:", why)


def stop_pump(why: str) -> None:
    if not state["pump"]:
        return
    if state["started"]:
        state["ran_today_s"] += time.time() - state["started"]
    state.update(pump=False, started=None, dry_since=None, flow=0.0)
    print("pump off:", why)


def word() -> str:
    if state["dry_lock"]:
        return "dry"
    if state["pump"]:
        return "nosupply" if state["flow"] < 1 else "filling"
    if state["level"] >= FULL_PCT:
        return "full"
    if state["level"] <= LOW_PCT:
        return "low"
    return "idle"


def report() -> None:
    total = state["ran_today_s"] + (time.time() - state["started"] if state["started"] else 0)
    device.update_widget(W_LEVEL, round(state["level"], 1))
    device.update_widget(W_FLOW, round(state["flow"], 1))
    device.update_widget(W_STATE, word())
    device.update_widget(W_PUMP, "ON" if state["pump"] else "OFF")
    device.update_widget(W_AUTO, "ON" if state["auto"] else "OFF")
    device.update_widget(W_TODAY, f"{int(total // 60)} min")


def control_loop() -> None:
    """Replace the two reads below with your own sensors."""
    while True:
        time.sleep(1)
        if state["pump"]:
            state["flow"] = random.uniform(22, 28)     # TODO: real flow sensor
            state["level"] = min(100.0, state["level"] + 0.4)
        else:
            state["flow"] = 0.0
            state["level"] = max(0.0, state["level"] - 0.02)   # TODO: real level sensor

        # A pump running with no water at the inlet wrecks its seals in
        # minutes, and the level alone cannot see it: the tank reads empty
        # whether the supply is dead or merely slow. Flow can. Twenty seconds,
        # not five — a pump takes a few seconds to prime, and a short window
        # locks out a healthy one on every start.
        if state["pump"] and state["flow"] < 1 and time.time() - (state["dry_since"] or 0) > 20:
            stop_pump("no flow - dry run")
            state["dry_lock"] = True
        if state["pump"] and state["flow"] >= 1:
            state["dry_since"] = time.time()

        if state["auto"] and not state["dry_lock"]:
            if not state["pump"] and state["level"] <= LOW_PCT:
                start_pump("level is low")
            if state["pump"] and state["level"] >= FULL_PCT:
                stop_pump("tank is full")

        report()


if __name__ == "__main__":
    threading.Thread(target=control_loop, daemon=True).start()
    device.run()
