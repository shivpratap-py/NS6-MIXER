# =====================================================================
# NS6 Mixer: main.py
#
# What this program does, in one loop:
#   1. Makes the ESP32 create its own Wi-Fi network (access point).
#   2. Serves a small website (index.html + style.css) from the ESP32.
#   3. Reads the turbidity sensor and decides IN WATER / OUT OF WATER.
#   4. Runs an AUTOMATIC CYCLE: press START (button or website) once and
#      the machine doses with the pump, mixes, optionally waits, then stops.
#      STOP ends it at any time. Manual pump/mixer switches are on the website.
#   5. Shows status on the OLED and prints it to the Thonny Shell.
#
# Files that must be on the ESP32 (root folder):
#   main.py, index.html, style.css, ssd1306.py
# =====================================================================

import network                 # Wi-Fi
import socket                  # lets us build a tiny web server
import os                      # used to find the size of files we send
from machine import Pin, ADC, I2C
from time import sleep_ms, ticks_ms, ticks_diff
# ticks_ms() gives milliseconds since boot. Always compare times with
# ticks_diff(a, b), because the counter wraps around after a long time.

try:
    import json                # turns Python dictionaries into text for the website
except ImportError:
    import ujson as json       # name used on some older MicroPython versions
try:
    import ssd1306             # OLED driver file that you upload to the board
except ImportError:
    ssd1306 = None             # no driver file: the program still runs, without a display

# ---------------------------------------------------------------------
# Settings you may want to change
# ---------------------------------------------------------------------
SSID = "NS6_Mixer"             # name of the Wi-Fi network the ESP32 creates
PASSWORD = "NS6Control123"     # must be at least 8 characters
PORT = 80                      # standard web port, so the address is just 192.168.4.1

DIVIDER_RATIO = 0.6            # 15k / (10k + 15k): the resistor divider in front of GPIO34
THRESHOLD = 2250               # raw ADC value that separates water from air (NOT calibrated yet)
HYST = 20                      # hysteresis: the reading must go 20 counts past the threshold
                               # before the state changes, which stops flicker near the edge

HEARTBEAT_TIMEOUT_MS = 8000    # website outputs switch off if the page is silent this long
SERIAL_PRINT_MS = 1000         # how often a status line is printed to the Shell
LONG_PRESS_MS = 1000           # hold time that counts as a long press (START uses taps only)

# ----- Automatic cycle (START once, the machine does the rest) -----
# TEST VALUES. Set them from your pump calibration and supervised jar test
# before you use any chemical. Plain water is fine for testing.
DOSE_S = 5                     # seconds the pump runs (the mixer runs too)
MIX_S = 20                     # seconds of mixing after dosing
SETTLE_S = 0                   # seconds with everything OFF before the final reading (0 = skip)
MAX_DOSE_S = 60                # safety cap: the cycle refuses to start if DOSE_S is larger
REQUIRE_WATER = True           # only run while the sensor reads IN WATER; stop if it reads
                               # OUT OF WATER for 3 s. Set False only for bench tests.

# Optional extra buttons. Put a GPIO number here (button wired to GND) to add
# a dedicated pump or mixer button. Leave as None if you only have two buttons.
PUMP_BUTTON_PIN = None         # for example 18
MIXER_BUTTON_PIN = None        # for example 19

BUZZER_ON = 1                  # use 0 if your buzzer module beeps when the pin is LOW

# ---------------------------------------------------------------------
# Hardware setup. The motor signal pins are created with value=0 so both
# outputs are OFF from the very first moment after every reset.
# ---------------------------------------------------------------------
pump = Pin(25, Pin.OUT, value=0)               # signal to the pump MOSFET module
mixer = Pin(26, Pin.OUT, value=0)              # signal to the mixer MOSFET module
buzzer = Pin(27, Pin.OUT, value=1 - BUZZER_ON)  # starts in the silent state
stop_btn = Pin(33, Pin.IN, Pin.PULL_UP)        # emergency stop; pressed = connected to GND = 0

sensor = ADC(Pin(34))          # turbidity sensor, through the voltage divider
sensor.atten(ADC.ATTN_11DB)    # lets the ADC measure up to about 3.1 V

oled = None                    # filled in by main() if the display is found


class Button:
    """Reads one push button and tells us what kind of press happened.

    The button connects the pin to GND when pressed, and the internal
    pull-up makes the pin read 1 when it is not pressed. So pressed = 0.

    update() returns:
      "short"  once, when the button is released after a quick tap
      "long"   once, when the button has been held for LONG_PRESS_MS
      None     the rest of the time
    """
    def __init__(self, pin_no):
        self.pin = Pin(pin_no, Pin.IN, Pin.PULL_UP)
        self.down_at = None        # time the press started, or None if not pressed
        self.long_done = False     # True once the "long" event has been reported

    def update(self, now):
        if self.pin.value() == 0:                      # button is down
            if self.down_at is None:                   # it just went down
                self.down_at = now
                self.long_done = False
            elif not self.long_done and ticks_diff(now, self.down_at) >= LONG_PRESS_MS:
                self.long_done = True                  # report the hold only once
                return "long"
        elif self.down_at is not None:                 # button was released
            held = ticks_diff(now, self.down_at)
            was_long = self.long_done
            self.down_at = None
            if not was_long and held >= 40:            # under 40 ms is contact bounce
                return "short"
        return None


start_btn = Button(32)         # START button: tap = mixer, hold = pump
extra_buttons = []             # optional dedicated buttons, as (device name, Button)
if PUMP_BUTTON_PIN is not None:
    extra_buttons.append(("pump", Button(PUMP_BUTTON_PIN)))
if MIXER_BUTTON_PIN is not None:
    extra_buttons.append(("mixer", Button(MIXER_BUTTON_PIN)))

# ---------------------------------------------------------------------
# Shared state. The website receives this dictionary as JSON, so the
# key names here are exactly the names the web page reads.
#   pump_src / mixer_src say who switched the output on: "web" or "button".
# ---------------------------------------------------------------------
state = {"raw": 0, "pin_mv": 0, "sensor_mv": 0, "water": "--",
         "pump": False, "mixer": False, "adc_warn": False,
         "pump_src": "", "mixer_src": "",
         # automatic cycle: phase is IDLE, DOSING, MIXING, SETTLING, DONE or STOPPED
         "auto": False, "phase": "IDLE", "phase_left": 0, "cycle_pct": 0,
         # readings taken at the start and at the end of the cycle (for the Before / After card)
         "start_raw": None, "end_raw": None, "start_mv": None, "end_mv": None,
         "msg": ""}

last_beat = ticks_ms()         # time of the last message from the website


def beep(count=1):
    """Short beeps from the buzzer (blocks for about 140 ms per beep)."""
    for _ in range(count):
        buzzer.value(BUZZER_ON)
        sleep_ms(70)
        buzzer.value(1 - BUZZER_ON)
        sleep_ms(70)


# ---------------------------------------------------------------------
# Outputs: pump and mixer
# ---------------------------------------------------------------------
def force_off(name):
    """Switch one output off immediately, with no beep and no message."""
    (pump if name == "pump" else mixer).value(0)
    state[name] = False
    state[name + "_src"] = ""


def set_output(name, on, source="web"):
    """Switch "pump" or "mixer" on or off and remember who did it.

    Only outputs started from the website use the heartbeat watchdog.
    """
    pin = pump if name == "pump" else mixer
    if state[name] != on:                      # only act if something really changes
        if on:
            pin.value(1)
            state[name] = True
            state[name + "_src"] = source
        else:
            force_off(name)
        print(name.upper(), "ON" if on else "OFF", "(%s)" % source)
        beep(1)


def all_off(reason, quiet=False):
    """Emergency stop: both outputs LOW. quiet=True skips the beeps."""
    changed = state["pump"] or state["mixer"]
    force_off("pump")
    force_off("mixer")
    if state["auto"]:                          # STOP also ends a running cycle
        state["auto"] = False
        state["phase"] = "STOPPED"
        state["msg"] = "Stopped: " + reason
        changed = True
    if changed:                                # stay silent if nothing was running
        print("OUTPUTS OFF:", reason)
        if not quiet:
            beep(3)


def check_watchdog():
    """Switch off website-started outputs if the browser has gone quiet.

    The web page sends a heartbeat every 2 seconds. If none arrives for
    HEARTBEAT_TIMEOUT_MS (phone out of range, page closed, Wi-Fi lost),
    anything the website turned on is switched off. Outputs started with
    a button are left alone, because someone is standing at the machine.
    """
    if ticks_diff(ticks_ms(), last_beat) <= HEARTBEAT_TIMEOUT_MS:
        return                                 # heartbeat is recent: nothing to do
    lost = [n for n in ("pump", "mixer") if state[n] and state[n + "_src"] == "web"]
    if lost:
        for n in lost:
            force_off(n)
        print("OUTPUTS OFF: no heartbeat from the website:", lost)
        beep(3)


def check_buttons(now):
    """Turn button presses into actions."""
    if start_btn.update(now) == "short":       # tap START: begin the automatic cycle
        start_cycle("button")
    for name, btn in extra_buttons:            # optional dedicated buttons: one tap toggles
        if btn.update(now) == "short":
            if state["auto"]:
                state["msg"] = "Manual control is locked while the cycle runs"
            else:
                set_output(name, not state[name], "button")


# ---------------------------------------------------------------------
# Automatic cycle. start_cycle() checks the safety conditions and begins.
# step_cycle() is called on every pass of the main loop: it watches the
# timers and the water interlock and moves on to the next phase.
# Phases: DOSING (pump + mixer) -> MIXING (mixer) -> SETTLING (all off) -> DONE.
# A phase with 0 seconds is skipped.
# ---------------------------------------------------------------------
cycle_phases = []      # list of [name, seconds, pump_on, mixer_on]
cycle_index = 0        # which phase we are in
phase_start = 0        # when this phase began
cycle_start = 0        # when the whole cycle began
cycle_total_ms = 1     # length of the whole cycle (for the progress bar)
out_since = None       # when the sensor first read OUT OF WATER during the cycle


def start_cycle(source):
    """Begin the automatic cycle if every check passes.

    Returns None when started, or a text reason when it refuses.
    """
    global cycle_phases, cycle_index, cycle_start, cycle_total_ms, out_since
    if state["auto"]:
        return "Cycle already running"         # a second START tap is simply ignored
    if DOSE_S > MAX_DOSE_S:
        reason = "DOSE_S is above MAX_DOSE_S"
    elif DOSE_S + MIX_S + SETTLE_S <= 0:
        reason = "Set the cycle times in main.py"
    elif REQUIRE_WATER and state["water"] != "IN WATER":
        reason = "Sensor is not in water"
    else:
        reason = None
    if reason:
        state["msg"] = "Not started: " + reason
        print("CYCLE REFUSED:", reason)
        beep(3)
        return reason

    # Take over from any manual control: start from both outputs OFF.
    force_off("pump")
    force_off("mixer")
    cycle_phases = [p for p in (["DOSING", DOSE_S, True, True],
                                ["MIXING", MIX_S, False, True],
                                ["SETTLING", SETTLE_S, False, False]) if p[1] > 0]
    cycle_total_ms = sum(p[1] for p in cycle_phases) * 1000
    cycle_start = ticks_ms()
    cycle_index = -1                           # next_phase() moves this to 0
    out_since = None
    state["auto"] = True
    state["start_raw"] = state["raw"]          # reading before treatment
    state["start_mv"] = state["sensor_mv"]
    state["end_raw"] = None
    state["end_mv"] = None
    state["msg"] = ""
    print("CYCLE START (%s): raw before = %d" % (source, state["raw"]))
    next_phase()
    return None


def next_phase():
    """Move to the next phase, or finish if there are none left."""
    global cycle_index, phase_start
    cycle_index += 1
    if cycle_index >= len(cycle_phases):
        finish_cycle()
        return
    name, secs, pump_on, mixer_on = cycle_phases[cycle_index]
    phase_start = ticks_ms()
    state["phase"] = name
    # Source "auto": buttons cannot toggle these and the web watchdog ignores them.
    set_output("pump", pump_on, "auto")
    set_output("mixer", mixer_on, "auto")
    print("PHASE:", name, secs, "s")


def finish_cycle():
    """Normal end: outputs off, final reading stored, three beeps."""
    force_off("pump")
    force_off("mixer")
    state["auto"] = False
    state["phase"] = "DONE"
    state["phase_left"] = 0
    state["cycle_pct"] = 100
    state["end_raw"] = state["raw"]            # reading after treatment
    state["end_mv"] = state["sensor_mv"]
    state["msg"] = ""                          # clear any old message (for example the lock notice)
    print("CYCLE DONE: raw before = %d, after = %d" % (state["start_raw"], state["end_raw"]))
    beep(3)


def step_cycle(now):
    """Called on every pass of the main loop while a cycle runs."""
    global out_since
    if not state["auto"]:
        return

    # Interlock: if the sensor stays OUT OF WATER for 3 s, stop everything.
    if REQUIRE_WATER and state["water"] == "OUT OF WATER":
        if out_since is None:
            out_since = now
        elif ticks_diff(now, out_since) >= 3000:
            all_off("sensor out of water")
            return
    else:
        out_since = None

    # Update the numbers the website and OLED show.
    secs = cycle_phases[cycle_index][1]
    elapsed = ticks_diff(now, phase_start)
    state["phase_left"] = max(0, (secs * 1000 - elapsed + 999) // 1000)
    state["cycle_pct"] = min(100, ticks_diff(now, cycle_start) * 100 // cycle_total_ms)
    if elapsed >= secs * 1000:                 # this phase is finished
        next_phase()


# ---------------------------------------------------------------------
# Turbidity sensor
# ---------------------------------------------------------------------
def update_sensor():
    """Read the sensor, update the numbers, and decide IN WATER / OUT OF WATER."""
    # Average 16 readings to reduce noise. Two different numbers are kept:
    #   raw     = ADC count, 0 to 4095. This is what the threshold uses.
    #   pin_mv  = voltage at the GPIO34 pin in millivolts (after the divider).
    raw_total = 0
    uv_total = 0
    for _ in range(16):
        raw_total += sensor.read()
        uv_total += sensor.read_uv()           # microvolts at the pin
        sleep_ms(2)
    raw = raw_total // 16
    pin_mv = uv_total // 16 // 1000

    state["raw"] = raw
    state["pin_mv"] = pin_mv
    # Undo the divider to estimate the sensor's own output voltage.
    state["sensor_mv"] = int(pin_mv / DIVIDER_RATIO)
    # The pin must never go above about 3.1 V. If it does, the divider is wrong.
    state["adc_warn"] = pin_mv > 3100

    # Higher raw value = OUT OF WATER, lower = IN WATER.
    # Between THRESHOLD - HYST and THRESHOLD + HYST the old answer is kept.
    old = state["water"]
    if raw > THRESHOLD + HYST:
        new = "OUT OF WATER"
    elif raw < THRESHOLD - HYST:
        new = "IN WATER"
    elif old == "--":                          # first reading, inside the dead band
        new = "OUT OF WATER" if raw >= THRESHOLD else "IN WATER"
    else:
        new = old
    if new != old:
        state["water"] = new
        print("WATER:", new)
        if old != "--":                        # no beep for the very first reading
            beep(2)


def print_status():
    """One line to the Thonny Shell with everything useful."""
    print("raw %d | pin %d mV | sensor %d mV | %s | %s | pump %s | mixer %s%s" % (
        state["raw"], state["pin_mv"], state["sensor_mv"], state["water"], state["phase"],
        "ON" if state["pump"] else "OFF", "ON" if state["mixer"] else "OFF",
        " | ADC WARNING" if state["adc_warn"] else ""))


# ---------------------------------------------------------------------
# OLED (the display is 128x64 pixels; text is 8 pixels tall, 16 characters wide)
# ---------------------------------------------------------------------
def draw_oled():
    if oled is None:                           # display not found at start-up
        return
    try:
        oled.fill(0)                           # clear the screen buffer
        if state["auto"]:                      # cycle running: phase and seconds left
            top = "%s %ds" % (state["phase"], state["phase_left"])
        elif state["phase"] == "DONE":
            top = "DONE %d>%d" % (state["start_raw"], state["end_raw"])   # raw before > after
        elif state["phase"] == "STOPPED":
            top = "STOPPED"
        else:
            top = "READY START=run"
        oled.text(top[:16], 0, 0)
        oled.text("Raw: %d" % state["raw"], 0, 16)
        oled.text(state["water"], 0, 32)
        oled.text("P:%s M:%s" % ("ON" if state["pump"] else "OFF",
                                 "ON" if state["mixer"] else "OFF"), 0, 48)
        oled.show()                            # send the buffer to the screen
    except OSError:                            # I2C hiccup: skip this frame, keep running
        pass


# ---------------------------------------------------------------------
# Web server. A web page request is just text over a socket, so we read
# the first line (for example "GET /api/status HTTP/1.1"), decide what to
# send back, and close the connection.
# ---------------------------------------------------------------------
def send(conn, code, ctype, body):
    """Send a complete HTTP response made of headers and a body."""
    if isinstance(body, str):
        body = body.encode()
    head = ("HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n"
            % (code, ctype, len(body)))
    conn.sendall(head.encode())
    if body:
        conn.sendall(body)


def send_file(conn, name, ctype):
    """Send a file stored on the ESP32, 512 bytes at a time (saves RAM)."""
    try:
        size = os.stat(name)[6]                # item 6 of os.stat() is the file size
        f = open(name, "rb")
    except OSError:                            # file is not on the board
        send(conn, "404 Not Found", "text/plain",
             "%s is missing on the ESP32. Upload it to the root folder." % name)
        return
    head = ("HTTP/1.1 200 OK\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n" % (ctype, size))
    conn.sendall(head.encode())
    while True:
        chunk = f.read(512)
        if not chunk:                          # empty read = end of file
            break
        conn.sendall(chunk)
    f.close()


def read_request(conn):
    """Read one HTTP request. Returns (method, path, body) or None."""
    data = b""
    # Keep reading until the blank line that ends the headers.
    while b"\r\n\r\n" not in data and len(data) < 2048:
        chunk = conn.recv(512)
        if not chunk:
            break
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    parts = lines[0].split(" ")                # ["POST", "/api/control", "HTTP/1.1"]
    if len(parts) < 2:
        return None
    # A POST also has a body whose length is given in the Content-Length header.
    length = 0
    for line in lines[1:]:
        if line.lower().startswith("content-length:"):
            length = int(line.split(":", 1)[1].strip())
    while len(body) < length and len(body) < 1024:
        chunk = conn.recv(256)
        if not chunk:
            break
        body += chunk
    # Drop anything after "?" in the path, for example "/index.html?x=1".
    return parts[0], parts[1].split("?")[0], body


def handle(conn):
    """Answer one request. This is the list of addresses the website can use."""
    global last_beat
    req = read_request(conn)
    if req is None:
        return
    method, path, body = req

    if path in ("/", "/index.html"):
        send_file(conn, "index.html", "text/html")
    elif path == "/style.css":
        send_file(conn, "style.css", "text/css")

    elif path == "/api/status":                # the page asks for this every second
        send(conn, "200 OK", "application/json", json.dumps(state))

    elif path == "/api/heartbeat":             # the page says "I am still here"
        last_beat = ticks_ms()
        send(conn, "200 OK", "application/json", '{"ok": true}')

    elif path == "/api/control":               # the page sends commands here
        if method != "POST":
            send(conn, "405 Method Not Allowed", "text/plain", "use POST")
            return
        # Accepted commands: {"pump": true}, {"mixer": false}, {"stop": true}.
        # Anything that is not exactly true/false is rejected.
        try:
            data = json.loads(body)
            for name in ("pump", "mixer"):
                if name in data and data[name] not in (True, False):
                    raise ValueError(name)
        except (ValueError, TypeError):
            send(conn, "400 Bad Request", "application/json", '{"ok": false}')
            return
        print("CONTROL:", data)
        if data.get("stop"):                   # emergency stop is handled first
            all_off("emergency stop from website")
        elif data.get("cycle"):                # start the automatic cycle
            start_cycle("web")
        for name in ("pump", "mixer"):
            if name in data:
                if state["auto"]:              # manual switches are locked during a cycle
                    state["msg"] = "Manual control is locked while the cycle runs"
                else:
                    set_output(name, data[name])   # source defaults to "web"
        last_beat = ticks_ms()                 # a command counts as a heartbeat too
        send(conn, "200 OK", "application/json", json.dumps(state))

    elif path == "/favicon.ico":               # browsers ask for this; answer "nothing"
        send(conn, "204 No Content", "text/plain", "")
    else:
        send(conn, "404 Not Found", "text/plain", "not found")


# ---------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------
def main():
    global oled

    # 1. Start the Wi-Fi access point. The ESP32 is then at 192.168.4.1.
    ap = network.WLAN(network.AP_IF)
    ap.active(True)
    ap.config(essid=SSID, password=PASSWORD, authmode=network.AUTH_WPA2_PSK)
    print("Wi-Fi:", SSID, ap.ifconfig())

    # 2. Start the OLED. A display problem must not stop the pump control,
    #    so any error here just means "run without a display".
    try:
        i2c = I2C(0, scl=Pin(22), sda=Pin(21))
        oled = ssd1306.SSD1306_I2C(128, 64, i2c)
    except Exception as e:
        print("OLED not available:", e)

    # 3. Start the web server.
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # lets us restart quickly
    srv.bind(("0.0.0.0", PORT))
    srv.listen(2)
    srv.settimeout(0.02)       # wait at most 20 ms for a visitor, so the loop keeps
                               # running fast enough to catch short button taps

    # Times of the last sensor read, display update and status print.
    last_sensor = ticks_ms() - 1000
    last_draw = ticks_ms() - 1000
    last_print = ticks_ms()

    try:
        while True:
            now = ticks_ms()

            # --- jobs that run on a timer ---
            if ticks_diff(now, last_sensor) >= 250:          # sensor: 4 times a second
                update_sensor()
                last_sensor = now
            if ticks_diff(now, last_draw) >= 500:            # OLED: 2 times a second
                draw_oled()
                last_draw = now
            if ticks_diff(now, last_print) >= SERIAL_PRINT_MS:   # Shell: once a second
                print_status()
                last_print = now

            # --- safety and buttons, checked on every pass ---
            if stop_btn.value() == 0:                        # STOP held: everything off
                all_off("stop button")
            else:
                check_buttons(now)
            check_watchdog()
            step_cycle(now)                                  # advances the automatic cycle

            # --- web visitors ---
            try:
                conn, _ = srv.accept()                       # waits up to 20 ms
            except OSError:                                  # nobody there: loop again
                continue
            try:
                conn.settimeout(2)                           # never wait forever on a phone
                handle(conn)
            except Exception as e:                           # one bad request must not crash us
                print("request error:", e)
            finally:
                conn.close()
    finally:
        # Runs on any exit, including Thonny's Stop button or an error.
        all_off("program ended", quiet=True)
        srv.close()


main()