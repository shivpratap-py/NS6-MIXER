"""Pretend ESP32 for testing the NS6 website on a PC (includes the automatic cycle).
Put this file in the same folder as index.html and style.css, then run:
    python mock_server.py
and open http://localhost:8080 in a browser (phone on the same Wi-Fi: use the PC's IP).
It copies the API in the NS6 handoff: /api/status, /api/control, /api/heartbeat,
plus the 8-second heartbeat watchdog. It does NOT test MicroPython, Wi-Fi AP mode,
the sensor or the GPIO pins. Only the website and the message formats.
"""
import json, math, os, time
from http.server import BaseHTTPRequestHandler, HTTPServer

PORT = 8080
HEARTBEAT_TIMEOUT = 8          # seconds, same as main.py
THRESHOLD, HYST = 2250, 20     # provisional values from the handoff
DIVIDER_RATIO = 0.6

state = {"pump": False, "mixer": False, "water": "OUT OF WATER"}
# Automatic cycle (same idea as main.py, with short test times)
DOSE_S, MIX_S, SETTLE_S = 5, 10, 3
cycle = {"start": None, "start_raw": None, "end_raw": None, "phase": "IDLE", "msg": ""}
last_beat = time.time()
HERE = os.path.dirname(os.path.abspath(__file__))


def fake_raw():
    # slow wave between about 1900 and 2350 so the status keeps changing
    return int(2125 + 225 * math.sin(time.time() / 6))


def update_cycle(raw):
    """Work out the cycle phase from the elapsed time, like step_cycle() in main.py."""
    if cycle["start"] is None:
        return
    t = time.time() - cycle["start"]
    total = DOSE_S + MIX_S + SETTLE_S
    if t < DOSE_S:
        cycle["phase"], left, state["pump"], state["mixer"] = "DOSING", DOSE_S - t, True, True
    elif t < DOSE_S + MIX_S:
        cycle["phase"], left, state["pump"], state["mixer"] = "MIXING", DOSE_S + MIX_S - t, False, True
    elif t < total:
        cycle["phase"], left, state["pump"], state["mixer"] = "SETTLING", total - t, False, False
    else:
        cycle.update(start=None, phase="DONE", end_raw=raw, msg="")
        state["pump"] = state["mixer"] = False
        print("CYCLE DONE")
        return
    cycle["left"] = int(left) + 1
    cycle["pct"] = int(t * 100 / total)


def status():
    raw = fake_raw()
    update_cycle(raw)
    if raw > THRESHOLD + HYST:
        state["water"] = "OUT OF WATER"
    elif raw < THRESHOLD - HYST:
        state["water"] = "IN WATER"
    pin_mv = int(raw * 3300 / 4095)
    auto = cycle["start"] is not None
    return {"raw": raw, "pin_mv": pin_mv, "sensor_mv": int(pin_mv / DIVIDER_RATIO),
            "water": state["water"], "pump": state["pump"], "mixer": state["mixer"],
            "adc_warn": False, "pump_src": "auto" if auto and state["pump"] else "",
            "mixer_src": "auto" if auto and state["mixer"] else "",
            "auto": auto, "phase": cycle["phase"], "phase_left": cycle.get("left", 0) if auto else 0,
            "cycle_pct": cycle.get("pct", 0) if auto else (100 if cycle["phase"] == "DONE" else 0),
            "start_raw": cycle["start_raw"], "end_raw": cycle["end_raw"],
            "start_mv": int(cycle["start_raw"] * 3300 / 4095 / DIVIDER_RATIO) if cycle["start_raw"] else None,
            "end_mv": int(cycle["end_raw"] * 3300 / 4095 / DIVIDER_RATIO) if cycle["end_raw"] else None,
            "msg": cycle["msg"]}


def watchdog():
    global last_beat
    if cycle["start"] is None and (state["pump"] or state["mixer"]) and time.time() - last_beat > HEARTBEAT_TIMEOUT:
        state["pump"] = state["mixer"] = False
        print("WATCHDOG: no heartbeat for %ds, both outputs forced OFF" % HEARTBEAT_TIMEOUT)


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, name, ctype):
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            with open(path, "rb") as f:
                self.send(200, f.read(), ctype)
        else:
            self.send(404, "%s missing (the real ESP32 would say the same)" % name, "text/plain")

    def do_GET(self):
        watchdog()
        if self.path in ("/", "/index.html"):
            self.send_file("index.html", "text/html")
        elif self.path == "/style.css":
            self.send_file("style.css", "text/css")
        elif self.path == "/api/status":
            self.send(200, json.dumps(status()), "application/json")
        else:
            self.send(404, "not found", "text/plain")

    def do_POST(self):
        global last_beat
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n).decode() if n else ""
        if self.path == "/api/heartbeat":
            last_beat = time.time()
            self.send(200, json.dumps({"ok": True}), "application/json")
        elif self.path == "/api/control":
            print("CONTROL received:", raw)
            try:
                data = json.loads(raw)
            except ValueError:
                self.send(400, json.dumps({"ok": False, "error": "bad json"}), "application/json")
                return
            if data.get("cycle") and cycle["start"] is None:
                cycle.update(start=time.time(), start_raw=fake_raw(), end_raw=None, msg="")
                print("CYCLE START")
            for key in ("pump", "mixer"):
                if key in data and cycle["start"] is not None:
                    cycle["msg"] = "Manual control is locked while the cycle runs"
                elif key in data:
                    state[key] = bool(data[key]) if not isinstance(data[key], str) \
                        else data[key].lower() in ("on", "true", "1", "start")
            if data.get("stop") or data.get("emergency") or data.get("action") == "stop":
                state["pump"] = state["mixer"] = False
                if cycle["start"] is not None:
                    cycle.update(start=None, phase="STOPPED", msg="Stopped: emergency stop")
                print("EMERGENCY STOP: both OFF")
            last_beat = time.time()
            self.send(200, json.dumps(status()), "application/json")
        else:
            self.send(404, "not found", "text/plain")

    def do_HEAD(self):
        self.do_GET()

    def log_message(self, fmt, *args):
        if "/api/" not in self.path:
            print(self.address_string(), fmt % args)


print("Mock NS6 on http://localhost:%d  (Ctrl+C to stop)" % PORT)
HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()