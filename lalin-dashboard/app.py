import base64
import json
import math
import os
import threading
import time

import paho.mqtt.client as mqtt
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

load_dotenv()

# ---------- Roboflow ----------
API_KEY = os.getenv("ROBOFLOW_API_KEY", "")
WORKSPACE = os.getenv("ROBOFLOW_WORKSPACE", "")
WORKFLOW_ID = os.getenv("ROBOFLOW_WORKFLOW_ID", "")
API_URL = os.getenv("ROBOFLOW_API_URL", "https://serverless.roboflow.com").rstrip("/")

# ---------- MQTT (leave MQTT_HOST empty to disable) ----------
MQTT_HOST = os.getenv("MQTT_HOST", "")
MQTT_PORT = int(os.getenv("MQTT_PORT", "1883"))
MQTT_USER = os.getenv("MQTT_USER", "")
MQTT_PASS = os.getenv("MQTT_PASS", "")
TOPIC_DATA = os.getenv("MQTT_TOPIC", "lalin/kepadatan")       # app -> ESP32
TOPIC_STATUS = os.getenv("MQTT_STATUS_TOPIC", "lalin/status")  # ESP32 -> app
# Publish periodically, not per frame: lightweight for the ESP. The ESP treats data as stale
# after 10 s, so the interval must be < 10 s. After MQTT_MAX_AGE without a new detection,
# publishing stops and the ESP falls back to equal green times.
MQTT_INTERVAL = float(os.getenv("MQTT_INTERVAL", "3"))
MQTT_MAX_AGE = float(os.getenv("MQTT_MAX_AGE", "30"))

# ---------- ROI zones: the single source of truth for BOTH the page and the MQTT counts ----------
# Zone order = direction order on the ESP32: north, east, south, west.
# NOTE: the "arah" values are part of the MQTT payload / ESP32 protocol, so they stay as-is.
# Points are fractions (0-1) of the frame width/height, so they work at any resolution.
# The page edits them through /api/zones; changes are saved to zones.json next to this file.
REF_W, REF_H = 1920, 1080  # only used to convert the default pixel coordinates below


def _norm(pts):
    return [[x / REF_W, y / REF_H] for x, y in pts]


ZONES = [
    {"name": "Red → North", "dir": "North", "arah": "utara", "color": "#e63946",
     "pts": _norm([[622, 146], [593, 238], [465, 304], [260, 191], [143, 89], [292, 0], [391, 0]])},
    {"name": "Yellow → East", "dir": "East", "arah": "timur", "color": "#f2c200",
     "pts": _norm([[1328, 87], [1100, 403], [988, 388], [864, 286], [1103, 0], [1203, 0]])},
    {"name": "Blue → South", "dir": "South", "arah": "selatan", "color": "#2f6bff",
     "pts": _norm([[1382, 997], [1324, 1079], [1082, 1079], [706, 924], [886, 676]])},
    {"name": "Green → West", "dir": "West", "arah": "barat", "color": "#2fbf4a",
     "pts": _norm([[431, 718], [325, 890], [134, 1057], [76, 1050], [0, 970], [0, 816], [109, 636], [248, 558]])},
]
DEFAULT_PTS = [[list(p) for p in z["pts"]] for z in ZONES]
ZONES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zones.json")

# ---------- Traffic light parameters (keep in sync with lampu_lalin_mqtt.ino) ----------
GREEN_MIN, GREEN_MAX, GREEN_TOTAL = 5000, 25000, 40000
YELLOW, ALL_RED = 2000, 1000
F_RED, F_GREEN, F_YELLOW = 0, 1, 2

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
roboflow_session = requests.Session()

lock = threading.Lock()
counts = {z["arah"]: 0 for z in ZONES}
counts_time = 0.0          # when the last publishable detection happened
signal = None              # latest status from the ESP: {"a","f","d","t"}
mqtt_client = None


# =====================================================
# MQTT
# =====================================================
def start_mqtt():
    global mqtt_client
    if not MQTT_HOST:
        app.logger.warning("MQTT_HOST is empty: MQTT disabled.")
        return
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="lalin-flask")
    except AttributeError:  # paho-mqtt 1.x
        client = mqtt.Client(client_id="lalin-flask")
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)

    def on_connect(c, userdata, flags, rc, *args):
        app.logger.info("MQTT connected (%s)", rc)
        c.subscribe(TOPIC_STATUS)

    def on_message(c, userdata, msg):
        global signal
        try:
            d = json.loads(msg.payload)
            with lock:
                signal = {"a": int(d["a"]), "f": int(d["f"]), "d": int(d["d"]), "t": time.time()}
        except (ValueError, KeyError, TypeError):
            pass

    client.on_connect = on_connect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)  # does not block startup
    client.loop_start()
    mqtt_client = client
    threading.Thread(target=publisher, daemon=True).start()


def publisher():
    """Send the vehicle count per direction every MQTT_INTERVAL seconds (~60-byte payload)."""
    while True:
        time.sleep(MQTT_INTERVAL)
        with lock:
            fresh = counts_time and time.time() - counts_time <= MQTT_MAX_AGE
            payload = json.dumps(counts, separators=(",", ":"))
        if fresh and mqtt_client.is_connected():
            mqtt_client.publish(TOPIC_DATA, payload, qos=0)


# =====================================================
# ROI
# =====================================================
def inside(px, py, poly):
    c = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > py) != (yj > py) and px < (xj - xi) * (py - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


def zone_index(p, w, h):
    """Index of the zone that contains the center of box p (frame size w x h), or -1."""
    with lock:
        zone_pts = [z["pts"] for z in ZONES]
    for i, pts in enumerate(zone_pts):
        poly = [(x * w, y * h) for x, y in pts]
        if inside(p["x"], p["y"], poly):
            return i
    return -1


def valid_pts(all_pts):
    """One list of [x, y] fractions (0-1) per zone, in ZONES order, 3-50 points each."""
    if not isinstance(all_pts, list) or len(all_pts) != len(ZONES):
        return False
    for pts in all_pts:
        if not isinstance(pts, list) or not 3 <= len(pts) <= 50:
            return False
        for p in pts:
            if not isinstance(p, (list, tuple)) or len(p) != 2:
                return False
            for v in p:
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 1:
                    return False
    return True


def apply_pts(all_pts):
    with lock:
        for z, pts in zip(ZONES, all_pts):
            z["pts"] = [[float(x), float(y)] for x, y in pts]


def save_zones_file():
    with lock:
        data = {"pts": [z["pts"] for z in ZONES]}
    tmp = ZONES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, ZONES_FILE)


def load_zones():
    try:
        with open(ZONES_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if valid_pts(data.get("pts")):
            apply_pts(data["pts"])
            app.logger.info("Zones loaded from %s", ZONES_FILE)
        else:
            app.logger.warning("Ignoring %s: invalid zone data.", ZONES_FILE)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        app.logger.exception("Could not read %s; using default zones.", ZONES_FILE)


# =====================================================
# Traffic light countdown estimate (mirrors the ESP32 logic)
# =====================================================
GREEN_EMPTY = 5000  # green time (ms) for a direction with no vehicles; keep in sync with the .ino

def green_ms(direction, c):
    if c is None:                      # stale data -> the ESP splits the time equally
        return GREEN_TOTAL // 4
    if c[direction] <= 0:
        return GREEN_EMPTY
    active = sum(1 for v in c if v > 0)
    total = sum(c)
    spare = GREEN_TOTAL - (4 - active) * GREEN_EMPTY - active * GREEN_MIN
    return min(GREEN_MAX, GREEN_MIN + spare * c[direction] // total)


def signal_view():
    with lock:
        s = dict(signal) if signal else None
        fresh = counts_time and time.time() - counts_time <= MQTT_MAX_AGE
        c = [counts[z["arah"]] for z in ZONES] if fresh else None
    base = {"mqtt": bool(MQTT_HOST) and bool(mqtt_client and mqtt_client.is_connected())}
    if not s:
        return {**base, "connected": False}
    remaining = s["d"] - (time.time() - s["t"]) * 1000
    if remaining < -5000:  # the ESP has been silent for too long
        return {**base, "connected": False}
    remaining = max(0.0, remaining)

    a, f, t = s["a"], s["f"], remaining
    next_green = {a: 0.0} if f == F_GREEN else {}
    for _ in range(16):  # simulate the following phases
        if f == F_RED:
            f, dur = F_GREEN, green_ms(a, c)
            next_green.setdefault(a, t)
        elif f == F_GREEN:
            f, dur = F_YELLOW, YELLOW
        else:
            a, f, dur = (a + 1) % 4, F_RED, ALL_RED
        t += dur
        if len(next_green) == 4:
            break

    # The state strings and the "arah" / "sisa_ms" keys are consumed by the front end; keep them.
    lamps = []
    for i, z in enumerate(ZONES):
        if i == s["a"] and s["f"] == F_GREEN:
            state, time_left = "hijau", remaining
        elif i == s["a"] and s["f"] == F_YELLOW:
            state, time_left = "kuning", remaining
        else:
            state, time_left = "merah", next_green.get(i, 0)
        lamps.append({"arah": z["arah"], "state": state, "sisa_ms": int(time_left)})
    return {**base, "connected": True, "lamps": lamps}


# =====================================================
# Roboflow helpers
# =====================================================
def find_predictions(node):
    """Find the 'predictions' list (detection boxes) anywhere in the workflow response."""
    found = []
    if isinstance(node, dict):
        preds = node.get("predictions")
        if isinstance(preds, list) and preds and isinstance(preds[0], dict) and "x" in preds[0]:
            found.extend(preds)
        else:
            for v in node.values():
                found.extend(find_predictions(v))
    elif isinstance(node, list):
        for v in node:
            found.extend(find_predictions(v))
    return found


def find_classes(node):
    """Classification / box-less results: dicts with 'class' + 'confidence' but no 'x'."""
    found = []
    if isinstance(node, dict):
        if "class" in node and "confidence" in node and "x" not in node:
            found.append({"class": node["class"], "confidence": node["confidence"]})
        for v in node.values():
            found.extend(find_classes(v))
    elif isinstance(node, list):
        for v in node:
            found.extend(find_classes(v))
    return found


def label_of(p):
    """Use the classification result (e.g. car model) when present, otherwise the detection class."""
    cls = p.get("class", "object")
    for c in p.get("classification_predictions") or []:
        top = c.get("top")
        if top:
            return f"{cls}: {top}"
        sub = c.get("predictions")
        if isinstance(sub, list) and sub:
            best = max(sub, key=lambda s: s.get("confidence", 0))
            return f"{cls}: {best.get('class')}"
    return cls


def shorten(node):
    """Truncate long strings (base64 images) so the raw response stays small."""
    if isinstance(node, dict):
        return {k: shorten(v) for k, v in node.items()}
    if isinstance(node, list):
        return [shorten(v) for v in node]
    if isinstance(node, str) and len(node) > 300:
        return node[:40] + "...(truncated)"
    return node


# =====================================================
# Routes
# =====================================================
@app.route("/")
def index():
    with lock:
        zones = [dict(z) for z in ZONES]
    return render_template(
        "index.html",
        model_id=f"{WORKSPACE}/{WORKFLOW_ID}" if WORKFLOW_ID else "",
        zones=zones,
    )


@app.route("/api/zones", methods=["GET", "POST", "DELETE"])
def api_zones():
    """GET = read zones, POST {"pts": [...]} = save edited zones, DELETE = restore defaults."""
    if request.method == "POST":
        body = request.get_json(silent=True)
        pts = body.get("pts") if isinstance(body, dict) else None
        if not valid_pts(pts):
            return jsonify(error=f"Invalid zones: expected {len(ZONES)} zones with 3-50 points each, "
                                 "and x/y values between 0 and 1."), 400
        apply_pts(pts)
        try:
            save_zones_file()
        except OSError:
            app.logger.exception("Could not write %s", ZONES_FILE)
            return jsonify(error="Zones were applied but could not be saved to disk."), 500
    elif request.method == "DELETE":
        apply_pts(DEFAULT_PTS)
        try:
            os.remove(ZONES_FILE)
        except FileNotFoundError:
            pass
        except OSError:
            app.logger.exception("Could not delete %s", ZONES_FILE)
    with lock:
        return jsonify(zones=[dict(z) for z in ZONES])


@app.route("/api/signal")
def api_signal():
    return jsonify(signal_view())


@app.route("/api/detect", methods=["POST"])
def detect():
    global counts_time
    if not (API_KEY and WORKSPACE and WORKFLOW_ID):
        return jsonify(error="ROBOFLOW_API_KEY, ROBOFLOW_WORKSPACE, or ROBOFLOW_WORKFLOW_ID is not set in .env"), 500

    file = request.files.get("image")
    if file is None:
        return jsonify(error="No image was sent."), 400

    try:
        confidence = float(request.form.get("confidence", "40"))
        if not 0 <= confidence <= 100:
            raise ValueError
    except ValueError:
        return jsonify(error="Confidence must be a number from 0 to 100."), 400

    try:  # size of the submitted image, used to scale the ROIs
        img_w = float(request.form.get("width", REF_W))
        img_h = float(request.form.get("height", REF_H))
        if img_w <= 0 or img_h <= 0:
            raise ValueError
    except ValueError:
        return jsonify(error="Invalid image size."), 400
    publish = request.form.get("publish", "1") == "1"

    min_conf = confidence / 100
    img_b64 = base64.b64encode(file.read()).decode("ascii")

    try:
        resp = roboflow_session.post(
            f"{API_URL}/{WORKSPACE}/workflows/{WORKFLOW_ID}",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"},
            json={"inputs": {"image": {"type": "base64", "value": img_b64}}},
            timeout=60,
        )
    except requests.RequestException as exc:
        app.logger.exception("Could not reach Roboflow: %s", exc)
        return jsonify(error="Could not reach the Roboflow service."), 502

    if resp.status_code != 200:
        app.logger.error("Roboflow responded %s: %s", resp.status_code, resp.text[:1000])
        return jsonify(error="The Roboflow service returned an error."), 502

    try:
        data = resp.json()
    except ValueError:
        app.logger.exception("Roboflow returned a non-JSON response: %s", resp.text[:1000])
        return jsonify(error="The Roboflow service returned an invalid response."), 502

    if not isinstance(data, dict):
        app.logger.error("Roboflow returned JSON in an unexpected format.")
        return jsonify(error="The Roboflow service returned an invalid response."), 502

    outputs = data.get("outputs", data)
    preds = []
    for p in find_predictions(outputs):
        if p.get("confidence", 1) >= min_conf:
            preds.append({
                "x": p["x"], "y": p["y"], "width": p["width"], "height": p["height"],
                "confidence": p.get("confidence", 1), "class": label_of(p),
            })
    classes = [c for c in find_classes(outputs) if c["confidence"] >= min_conf]

    # Count vehicles per ROI. The result is only stored here; the publisher sends it to MQTT.
    zone_counts = {z["arah"]: 0 for z in ZONES}
    for p in preds:
        i = zone_index(p, img_w, img_h)
        if i >= 0:
            zone_counts[ZONES[i]["arah"]] += 1
    if publish and MQTT_HOST:
        with lock:
            counts.update(zone_counts)
            counts_time = time.time()

    return jsonify(
        predictions=preds, classes=classes, counts=zone_counts,
        raw=shorten(outputs), published=bool(publish and MQTT_HOST),
    )


load_zones()

if __name__ == "__main__":
    start_mqtt()
    app.run(host="127.0.0.1", port=5000, debug=False)
