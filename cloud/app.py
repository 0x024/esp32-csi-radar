#!/usr/bin/env python3
import base64
import hashlib
import hmac
import json
import os
import queue
import secrets
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8768"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_FILE = os.path.join(DATA_DIR, "csi_radar.db")
KEY_FILE = os.path.join(DATA_DIR, ".secret.key")
os.makedirs(DATA_DIR, exist_ok=True)

def load_or_create_secret_key():
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "rb") as f:
            k = f.read()
        if len(k) == 32:
            return k
    k = secrets.token_bytes(32)
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(k)
    return k

SECRET_KEY = load_or_create_secret_key()

def _keystream(nonce, length):
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(SECRET_KEY, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])

def encrypt_secret(plaintext):
    if not plaintext:
        return ""
    if plaintext.startswith("enc:v1:"):
        return plaintext
    raw = plaintext.encode("utf-8")
    nonce = secrets.token_bytes(16)
    ks = _keystream(nonce, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, ks))
    tag = hmac.new(SECRET_KEY, b"v1" + nonce + ct, hashlib.sha256).digest()[:16]
    return "enc:v1:" + base64.b64encode(nonce + tag + ct).decode("ascii")

def decrypt_secret(value):
    if not value:
        return ""
    if not isinstance(value, str) or not value.startswith("enc:v1:"):
        return str(value)
    try:
        blob = base64.b64decode(value[7:])
        nonce, tag, ct = blob[:16], blob[16:32], blob[32:]
        expected = hmac.new(SECRET_KEY, b"v1" + nonce + ct, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            return ""
        ks = _keystream(nonce, len(ct))
        return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8")
    except Exception:
        return ""

def mask_secret(plaintext):
    if not plaintext:
        return ""
    n = len(plaintext)
    if n <= 8:
        return plaintext[:2] + "••••" + plaintext[-2:]
    return plaintext[:6] + "••••" + plaintext[-4:]

def public_settings():
    cfg = dict(settings_cache)
    raw_url = decrypt_secret(cfg.get("webhook_url", ""))
    cfg.pop("webhook_url", None)
    cfg["webhook_configured"] = bool(raw_url)
    cfg["webhook_url_masked"] = mask_secret(raw_url)
    return cfg

CST = timezone(timedelta(hours=8))

def now_cst():
    return datetime.now(CST)

def fmt_time(dt=None):
    return (dt or now_cst()).strftime("%Y-%m-%d %H:%M:%S")

def fmt_hms(dt=None):
    return (dt or now_cst()).strftime("%H:%M:%S")

def today_str():
    return now_cst().strftime("%Y-%m-%d")

lock = threading.Lock()
sse_clients = set()

# ===== SQLite Database Layer =====
db_conn = sqlite3.connect(DB_FILE, check_same_thread=False)
db_conn.row_factory = sqlite3.Row

def init_db():
    with db_conn:
        db_conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                threshold REAL NOT NULL,
                ssid TEXT DEFAULT '',
                ip TEXT DEFAULT '',
                gw TEXT DEFAULT '',
                channel INTEGER DEFAULT 0,
                rssi INTEGER DEFAULT 0,
                last_seen_str TEXT DEFAULT '--',
                updated_at REAL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY,
                device_id TEXT NOT NULL,
                device_name TEXT NOT NULL,
                day TEXT NOT NULL,
                hour INTEGER NOT NULL,
                start_ts REAL NOT NULL,
                start_str TEXT NOT NULL,
                end_ts REAL,
                end_str TEXT,
                duration_s REAL DEFAULT 0,
                peak_score REAL DEFAULT 0,
                ssid TEXT DEFAULT '',
                rssi INTEGER DEFAULT 0,
                ip TEXT DEFAULT '',
                active INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_events_dev_day ON events(device_id, day);
            CREATE INDEX IF NOT EXISTS idx_events_start ON events(start_ts DESC);
        """)
        # Close any stale active events left from a previous crash/restart
        db_conn.execute(
            "UPDATE events SET active = 0, end_str = COALESCE(NULLIF(end_str, '进行中'), '服务重启') WHERE active = 1"
        )

DEFAULT_SETTINGS = {
    "default_threshold": 7.5,
    "hold_seconds": 5,
    "sound_enabled": True,
    "webhook_enabled": False,
    "webhook_type": "serverchan",
    "webhook_url": "",
    "webhook_cooldown": 30,
}

settings_cache = dict(DEFAULT_SETTINGS)

def load_settings():
    cur = db_conn.execute("SELECT key, value FROM settings")
    for row in cur.fetchall():
        k = row["key"]
        if k in DEFAULT_SETTINGS:
            try:
                settings_cache[k] = json.loads(row["value"])
            except Exception:
                settings_cache[k] = row["value"]
    # Migrate any legacy plaintext webhook_url to encrypted format at rest
    cur_url = settings_cache.get("webhook_url", "")
    if cur_url and not str(cur_url).startswith("enc:v1:"):
        save_setting_locked("webhook_url", encrypt_secret(str(cur_url)))

def save_setting_locked(key, val):
    settings_cache[key] = val
    with db_conn:
        db_conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(val, ensure_ascii=False)),
        )

# ===== In-Memory Live Runtime State =====
runtime = {
    "devices": {},   # dev_id -> live telemetry, online, present, history, active_event, today_peak
    "last_webhook_ts": 0.0,
    "last_webhook_status": "未触发",
}

def make_runtime_device(dev_id, row=None):
    return {
        "online": False,
        "last_rx_ts": 0.0,
        "present": False,
        "last_motion_ts": 0.0,
        "active_event": None,
        "today_peak_day": today_str(),
        "today_peak_score": 0.0,
        "device": {
            "device": "ESP32-S3",
            "mac": dev_id,
            "ssid": row["ssid"] if row else "--",
            "ip": row["ip"] if row else "--",
            "gw": row["gw"] if row else "--",
            "channel": row["channel"] if row else 0,
            "rssi": row["rssi"] if row else 0,
            "uptime_s": 0,
            "free_heap": 0,
            "pkts": 0,
            "hz": 0.0,
            "phy_mbps": 0.0,
            "score": 0.0,
            "raw": 0.0,
            "amp": [0.0] * 64,
        },
        "history": [],
    }

def load_devices_from_db():
    cur = db_conn.execute("SELECT * FROM devices ORDER BY updated_at DESC")
    for row in cur.fetchall():
        dev_id = row["id"]
        runtime["devices"][dev_id] = make_runtime_device(dev_id, row)

def get_db_device_locked(dev_id):
    return db_conn.execute("SELECT * FROM devices WHERE id = ?", (dev_id,)).fetchone()

def ensure_device_locked(dev_id):
    row = get_db_device_locked(dev_id)
    if not row:
        short_id = dev_id.replace(":", "")[-4:].upper() if dev_id else "0000"
        default_name = f"ESP32-S3 ({short_id})"
        default_thresh = float(settings_cache.get("default_threshold", 7.5))
        with db_conn:
            db_conn.execute(
                "INSERT INTO devices(id, name, threshold, updated_at) VALUES(?, ?, ?, ?)",
                (dev_id, default_name, default_thresh, time.time()),
            )
        row = get_db_device_locked(dev_id)
    if dev_id not in runtime["devices"]:
        runtime["devices"][dev_id] = make_runtime_device(dev_id, row)
    return row, runtime["devices"][dev_id]

def broadcast(event_name, payload):
    msg = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
    dead = []
    for q in list(sse_clients):
        try:
            q.put_nowait(msg)
        except queue.Full:
            dead.append(q)
    for q in dead:
        sse_clients.discard(q)

def send_webhook(title, content, extra_data=None, is_test=False):
    cfg = settings_cache
    wtype = (cfg.get("webhook_type") or "custom").strip()
    url_or_key = decrypt_secret(cfg.get("webhook_url") or "").strip()
    if not url_or_key:
        return False, "未填写 Webhook URL / Key"

    try:
        if wtype == "serverchan":
            url = url_or_key if url_or_key.startswith("http") else f"https://sctapi.ftqq.com/{url_or_key}.send"
            body = urllib.parse.urlencode({"title": title, "desp": content}).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        elif wtype == "pushplus":
            if url_or_key.startswith("http"):
                url = url_or_key
                payload = {"title": title, "content": content}
            else:
                url = "https://www.pushplus.plus/send"
                payload = {"token": url_or_key, "title": title, "content": content, "template": "txt"}
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        elif wtype == "wecom":
            payload = {"msgtype": "markdown", "markdown": {"content": f"### {title}\n{content}"}}
            req = urllib.request.Request(url_or_key, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        elif wtype == "dingtalk":
            payload = {"msgtype": "text", "text": {"content": f"{title}\n{content}"}}
            req = urllib.request.Request(url_or_key, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        elif wtype == "feishu":
            payload = {"msgtype": "text", "content": {"text": f"{title}\n{content}"}}
            req = urllib.request.Request(url_or_key, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})
        else:
            payload = {
                "event": "test" if is_test else "motion_detected",
                "title": title,
                "content": content,
                "time": fmt_time(),
                "data": extra_data or {},
            }
            req = urllib.request.Request(url_or_key, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"})

        with urllib.request.urlopen(req, timeout=8) as resp:
            code = resp.getcode()
            resp_text = resp.read(200).decode("utf-8", errors="ignore")
            status_msg = f"成功 (HTTP {code}) @ {fmt_hms()}"
            runtime["last_webhook_status"] = status_msg
            return True, f"{status_msg} {resp_text[:80]}"
    except Exception as e:
        err_msg = f"失败: {e} @ {fmt_hms()}"
        runtime["last_webhook_status"] = err_msg
        return False, err_msg

def trigger_webhook_async(ev):
    dname = ev.get("device_name") or ev.get("device_id") or "ESP32-S3"
    title = f"📡 [{dname}] 检测到有人活动"
    content = (
        f"设备：{dname} ({ev.get('ip', '--')})\n"
        f"时间：{ev['start_str']}\n"
        f"Wi-Fi：{ev['ssid']} (RSSI {ev['rssi']} dBm)\n"
        f"扰动峰值：{ev['peak_score']:.1f}"
    )
    ok, msg = send_webhook(title, content, extra_data=ev, is_test=False)
    print("[WEBHOOK]", ok, msg)
    broadcast("webhook_status", {"status": runtime["last_webhook_status"]})

def build_device_stats_locked(dev_id):
    day = today_str()
    row, rdev = ensure_device_locked(dev_id)

    agg = db_conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_s), 0) AS dur, COALESCE(MAX(peak_score), 0) AS peak "
        "FROM events WHERE device_id = ? AND day = ?",
        (dev_id, day),
    ).fetchone()

    hourly = [0] * 24
    for hr in db_conn.execute(
        "SELECT hour, COUNT(*) AS cnt FROM events WHERE device_id = ? AND day = ? GROUP BY hour",
        (dev_id, day),
    ).fetchall():
        h = int(hr["hour"])
        if 0 <= h < 24:
            hourly[h] = int(hr["cnt"])

    extra_occ = 0.0
    if rdev["present"] and rdev["active_event"]:
        extra_occ = max(0.0, time.time() - rdev["active_event"]["start_ts"])

    if rdev["today_peak_day"] != day:
        rdev["today_peak_day"] = day
        rdev["today_peak_score"] = 0.0

    peak = max(float(agg["peak"]), float(rdev["today_peak_score"]))
    return {
        "day": day,
        "today_triggers": int(agg["cnt"]),
        "today_occupied_sec": round(float(agg["dur"]) + extra_occ, 1),
        "today_peak_score": round(peak, 1),
        "last_seen_str": row["last_seen_str"] or "--",
        "hourly_triggers": hourly,
        "last_webhook_status": runtime["last_webhook_status"],
    }

def fetch_recent_events_locked(dev_id, limit=80):
    rows = db_conn.execute(
        "SELECT * FROM events WHERE device_id = ? ORDER BY start_ts DESC LIMIT ?",
        (dev_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]

def build_device_snapshot_locked(dev_id, include_history=False):
    row, rdev = ensure_device_locked(dev_id)
    snap = {
        "id": dev_id,
        "name": row["name"],
        "threshold": float(row["threshold"]),
        "online": rdev["online"],
        "present": rdev["present"],
        "device": rdev["device"],
        "stats": build_device_stats_locked(dev_id),
        "active_event": dict(rdev["active_event"]) if rdev["active_event"] else None,
        "events": fetch_recent_events_locked(dev_id, 80),
    }
    if include_history:
        snap["history"] = rdev["history"][-180:]
    return snap

def watchdog_loop():
    while True:
        time.sleep(1.0)
        now = time.time()
        updates = []

        with lock:
            hold_sec = float(settings_cache.get("hold_seconds", 5))
            for dev_id, rdev in list(runtime["devices"].items()):
                if rdev["online"] and (now - rdev["last_rx_ts"] > 10.0):
                    rdev["online"] = False
                    updates.append(("status", {"device_id": dev_id, "online": False}))

                if rdev["present"] and (now - rdev["last_motion_ts"] > hold_sec):
                    rdev["present"] = False
                    ev = rdev["active_event"]
                    if ev:
                        ev["end_ts"] = now
                        ev["end_str"] = fmt_time()
                        ev["duration_s"] = max(1.0, round(now - ev["start_ts"], 1))
                        ev["active"] = False
                        with db_conn:
                            db_conn.execute(
                                "UPDATE events SET end_ts=?, end_str=?, duration_s=?, peak_score=?, active=0 WHERE id=?",
                                (ev["end_ts"], ev["end_str"], ev["duration_s"], ev["peak_score"], ev["id"]),
                            )
                        rdev["active_event"] = None
                        updates.append(("event_update", {
                            "device_id": dev_id,
                            "event": dict(ev),
                            "stats": build_device_stats_locked(dev_id),
                        }))

        for ename, payload in updates:
            broadcast(ename, payload)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        if "/api/ingest" in (args[0] if args else ""):
            return
        super().log_message(format, *args)

    def send_json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/index.html"):
            idx = os.path.join(BASE_DIR, "index.html")
            with open(idx, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if self.path == "/api/health":
            with lock:
                online_cnt = sum(1 for r in runtime["devices"].values() if r["online"])
                total_cnt = len(runtime["devices"])
                ev_cnt = db_conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            self.send_json({
                "ok": True,
                "db": "sqlite3",
                "online_devices": online_cnt,
                "total_devices": total_cnt,
                "total_events": ev_cnt,
                "time": fmt_time(),
            })
            return

        if self.path == "/api/state":
            with lock:
                rows = db_conn.execute("SELECT id FROM devices ORDER BY updated_at DESC").fetchall()
                devices_map = {
                    r["id"]: build_device_snapshot_locked(r["id"], include_history=True)
                    for r in rows
                }
                payload = {
                    "settings": public_settings(),
                    "last_webhook_status": runtime["last_webhook_status"],
                    "devices": devices_map,
                }
            self.send_json(payload)
            return

        if self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            q = queue.Queue(maxsize=120)
            sse_clients.add(q)
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        self.wfile.write(msg.encode("utf-8"))
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except Exception:
                pass
            finally:
                sse_clients.discard(q)
            return

        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception:
            self.send_json({"error": "Invalid JSON"}, 400)
            return

        if self.path == "/api/ingest":
            now = time.time()
            dt = now_cst()
            day = dt.strftime("%Y-%m-%d")
            dev_id = (body.get("mac") or body.get("device") or "DEFAULT").strip().upper()
            fire_webhook_ev = None
            new_event = None

            with lock:
                row, rdev = ensure_device_locked(dev_id)
                rdev["online"] = True
                rdev["last_rx_ts"] = now
                dev = rdev["device"]

                for k in ("device", "mac", "ssid", "ip", "gw", "channel", "rssi", "uptime_s", "free_heap", "pkts", "hz", "phy_mbps", "score", "raw", "amp"):
                    if k in body:
                        dev[k] = body[k]

                # Periodically persist latest network metadata (every 15s)
                if now - float(row["updated_at"] or 0) > 15.0:
                    with db_conn:
                        db_conn.execute(
                            "UPDATE devices SET ssid=?, ip=?, gw=?, channel=?, rssi=?, updated_at=? WHERE id=?",
                            (dev.get("ssid", ""), dev.get("ip", ""), dev.get("gw", ""), int(dev.get("channel", 0)), int(dev.get("rssi", 0)), now, dev_id),
                        )

                score = float(dev.get("score", 0.0))
                raw_s = float(dev.get("raw", score))
                if rdev["today_peak_day"] != day:
                    rdev["today_peak_day"] = day
                    rdev["today_peak_score"] = 0.0
                if score > rdev["today_peak_score"]:
                    rdev["today_peak_score"] = round(score, 1)

                rdev["history"].append({"t": now, "score": score, "raw": raw_s})
                if len(rdev["history"]) > 240:
                    rdev["history"] = rdev["history"][-240:]

                thresh = float(row["threshold"])
                if score > thresh:
                    rdev["last_motion_ts"] = now
                    seen_str = fmt_time(dt)
                    if not rdev["present"]:
                        rdev["present"] = True
                        ev_id = int(now * 1000)
                        ev = {
                            "id": ev_id,
                            "device_id": dev_id,
                            "device_name": row["name"],
                            "day": day,
                            "hour": dt.hour,
                            "start_ts": now,
                            "start_str": seen_str,
                            "end_ts": None,
                            "end_str": "进行中",
                            "duration_s": 0.0,
                            "peak_score": round(score, 1),
                            "ssid": dev.get("ssid", "--"),
                            "rssi": int(dev.get("rssi", 0)),
                            "ip": dev.get("ip", "--"),
                            "active": True,
                        }
                        rdev["active_event"] = ev
                        with db_conn:
                            db_conn.execute(
                                "UPDATE devices SET last_seen_str=?, updated_at=? WHERE id=?",
                                (seen_str, now, dev_id),
                            )
                            db_conn.execute(
                                "INSERT INTO events(id, device_id, device_name, day, hour, start_ts, start_str, end_str, duration_s, peak_score, ssid, rssi, ip, active) "
                                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                                (ev_id, dev_id, row["name"], day, dt.hour, now, seen_str, "进行中", 0.0, ev["peak_score"], ev["ssid"], ev["rssi"], ev["ip"]),
                            )
                        new_event = dict(ev)

                        cooldown = float(settings_cache.get("webhook_cooldown", 30))
                        if settings_cache.get("webhook_enabled") and (now - runtime["last_webhook_ts"] >= cooldown):
                            runtime["last_webhook_ts"] = now
                            fire_webhook_ev = dict(ev)
                    else:
                        ev = rdev["active_event"]
                        if ev:
                            if score > ev["peak_score"]:
                                ev["peak_score"] = round(score, 1)
                            ev["duration_s"] = round(now - ev["start_ts"], 1)

                frame_payload = {
                    "device_id": dev_id,
                    "name": row["name"],
                    "threshold": thresh,
                    "online": True,
                    "present": rdev["present"],
                    "device": dev,
                    "stats": build_device_stats_locked(dev_id),
                    "active_event": dict(rdev["active_event"]) if rdev["active_event"] else None,
                    "server_time": fmt_hms(dt),
                }

            broadcast("csi", frame_payload)
            if new_event:
                broadcast("event_new", {"device_id": dev_id, "event": new_event})
            if fire_webhook_ev:
                threading.Thread(target=trigger_webhook_async, args=(fire_webhook_ev,), daemon=True).start()

            self.send_json({"ok": True, "threshold": thresh})
            return

        if self.path == "/api/settings":
            with lock:
                for k in ("default_threshold", "hold_seconds", "sound_enabled", "webhook_enabled", "webhook_type", "webhook_cooldown"):
                    if k in body:
                        save_setting_locked(k, body[k])
                if body.get("clear_webhook_url"):
                    save_setting_locked("webhook_url", "")
                elif "webhook_url" in body and str(body["webhook_url"]).strip():
                    save_setting_locked("webhook_url", encrypt_secret(str(body["webhook_url"]).strip()))
                if "device_id" in body and "threshold" in body:
                    dev_id = (body["device_id"] or "").strip().upper()
                    tval = round(float(body["threshold"]), 2)
                    with db_conn:
                        db_conn.execute("UPDATE devices SET threshold=? WHERE id=?", (tval, dev_id))
                    if body.get("set_as_default"):
                        save_setting_locked("default_threshold", tval)
                cfg = public_settings()
            broadcast("settings", {
                "settings": cfg,
                "device_id": (body.get("device_id") or "").strip().upper() or None,
                "threshold": body.get("threshold"),
            })
            self.send_json({"ok": True, "settings": cfg})
            return

        if self.path == "/api/device/rename":
            dev_id = (body.get("device_id") or "").strip().upper()
            name = (body.get("name") or "").strip()[:32]
            if not dev_id or not name:
                self.send_json({"error": "Invalid device_id or name"}, 400)
                return
            with lock:
                with db_conn:
                    db_conn.execute("UPDATE devices SET name=? WHERE id=?", (name, dev_id))
                    db_conn.execute("UPDATE events SET device_name=? WHERE device_id=?", (name, dev_id))
            broadcast("device_renamed", {"device_id": dev_id, "name": name})
            self.send_json({"ok": True, "device_id": dev_id, "name": name})
            return

        if self.path == "/api/device/delete":
            dev_id = (body.get("device_id") or "").strip().upper()
            with lock:
                with db_conn:
                    db_conn.execute("DELETE FROM devices WHERE id=?", (dev_id,))
                    db_conn.execute("DELETE FROM events WHERE device_id=?", (dev_id,))
                runtime["devices"].pop(dev_id, None)
            broadcast("device_deleted", {"device_id": dev_id})
            self.send_json({"ok": True})
            return

        if self.path == "/api/test-webhook":
            with lock:
                if "webhook_type" in body:
                    save_setting_locked("webhook_type", body["webhook_type"])
                if "webhook_url" in body and str(body["webhook_url"]).strip():
                    save_setting_locked("webhook_url", encrypt_secret(str(body["webhook_url"]).strip()))
                cfg = public_settings()
            broadcast("settings", {"settings": cfg})
            ok, msg = send_webhook(
                "📡 ESP32-S3 Wi-Fi CSI 雷达测试推送",
                f"测试成功！你的 Webhook / 微信推送已连通。\n时间：{fmt_time()}",
                is_test=True,
            )
            broadcast("webhook_status", {"status": runtime["last_webhook_status"]})
            self.send_json({"ok": ok, "message": msg, "settings": cfg})
            return

        if self.path == "/api/clear-events":
            dev_id = (body.get("device_id") or "").strip().upper()
            with lock:
                if dev_id:
                    with db_conn:
                        db_conn.execute("DELETE FROM events WHERE device_id=?", (dev_id,))
                        db_conn.execute("UPDATE devices SET last_seen_str='--' WHERE id=?", (dev_id,))
                    if dev_id in runtime["devices"]:
                        runtime["devices"][dev_id]["today_peak_score"] = 0.0
                    stats = build_device_stats_locked(dev_id)
                else:
                    stats = None
            if dev_id and stats:
                broadcast("events_cleared", {"device_id": dev_id, "stats": stats})
            self.send_json({"ok": True})
            return

        self.send_json({"error": "Not found"}, 404)

if __name__ == "__main__":
    init_db()
    load_settings()
    load_devices_from_db()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"ESP32-S3 SQLite Multi-Device CSI Radar listening on http://0.0.0.0:{PORT}")
    server.serve_forever()
