# server.py
import os
import sys
os.environ['TF_USE_LEGACY_KERAS'] = '1'  # 強制使用 Keras 2，相容 Teachable Machine .h5

# Windows 中文環境（cp950）輸出導向檔案時，emoji 會造成 UnicodeEncodeError
for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

import base64
import binascii
import csv
import io
import json
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import tensorflow as tf
from flask import Flask, Response, abort, jsonify, render_template, request, send_from_directory
from PIL import Image, UnidentifiedImageError

from storage import Storage

BASE_DIR = Path(__file__).resolve().parent
MODEL_PATH = BASE_DIR / "model" / "keras_model.h5"
LABELS_PATH = BASE_DIR / "model" / "labels.txt"
DATA_DIR = BASE_DIR / "data"

# ── 警報設定（與手機端一致：Without Mask ≥ 80%，3 秒冷卻） ──────
ALERT_LABEL = os.environ.get("TEACHCAM_ALERT_LABEL", "Without Mask")
ALERT_THRESHOLD = float(os.environ.get("TEACHCAM_ALERT_THRESHOLD", "0.8"))
ALERT_COOLDOWN_S = float(os.environ.get("TEACHCAM_ALERT_COOLDOWN", "3"))
DEVICE_TIMEOUT_S = 10  # 超過此秒數沒收到影像視為離線

app = Flask(__name__)

# ── 載入 Teachable Machine 模型 ──────────────────────────────
model = tf.keras.models.load_model(str(MODEL_PATH), compile=False)
model_lock = threading.Lock()

with open(LABELS_PATH, "r", encoding="utf-8") as f:
    labels = [line.strip().split(" ", 1)[-1] for line in f if line.strip()]

print(f"✅ 模型載入完成，類別：{labels}")

storage = Storage(DATA_DIR / "teachcam.db", DATA_DIR / "snapshots")

# ── 即時狀態（記憶體中，給儀表板用） ────────────────────────
live_lock = threading.Lock()
live: dict[str, dict] = {}  # device -> 狀態


def _update_live(device: str, ts: float, probs: dict, latency_ms: float, jpeg: bytes):
    """更新裝置即時狀態，回傳是否應觸發警報。"""
    with live_lock:
        st = live.get(device)
        if st is None:
            st = live[device] = {
                "frame_times": deque(maxlen=50),
                "history": deque(maxlen=200),  # 最近 200 幀的機率
                "last_alert": 0.0,
            }
        st["frame_times"].append(ts)
        st["history"].append((ts, [probs[lb] for lb in labels]))
        st.update(ts=ts, probs=probs, latency_ms=latency_ms, jpeg=jpeg)

        if probs.get(ALERT_LABEL, 0.0) >= ALERT_THRESHOLD and ts - st["last_alert"] >= ALERT_COOLDOWN_S:
            st["last_alert"] = ts
            return True
    return False


# ── 推論端點（手機端使用，回應格式不可變動） ──────────────────
@app.route("/predict", methods=["POST"])
def predict():
    t0 = time.perf_counter()
    data = request.get_json(force=True, silent=True) or {}
    b64 = data.get("image", "")
    if not b64:
        return jsonify({"error": "missing image"}), 400

    try:
        img_bytes = base64.b64decode(b64)
        img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    except (binascii.Error, UnidentifiedImageError, OSError):
        return jsonify({"error": "invalid image"}), 400

    if img.size != (224, 224):  # client 正常會送 224×224，保險起見
        img = img.resize((224, 224))
    arr = np.asarray(img, dtype=np.float32) / 127.5 - 1.0          # [-1, 1]
    arr = np.expand_dims(arr, axis=0)                               # [1,224,224,3]

    with model_lock:
        preds = model(arr, training=False).numpy()[0]

    result = [{"label": labels[i], "probability": float(p)} for i, p in enumerate(preds)]

    # 紀錄（不影響回應）
    ts = time.time()
    device = request.remote_addr or "unknown"
    probs = {r["label"]: r["probability"] for r in result}
    latency_ms = (time.perf_counter() - t0) * 1000
    try:
        storage.add_prediction(ts, device, probs, latency_ms)
        if _update_live(device, ts, probs, latency_ms, img_bytes):
            storage.add_event(ts, device, ALERT_LABEL, probs[ALERT_LABEL], img_bytes)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 紀錄失敗：{e}")

    return jsonify(result)


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "model": MODEL_PATH.name, "labels": labels})


# ── 儀表板 ───────────────────────────────────────────────────
@app.route("/")
@app.route("/dashboard")
def dashboard():
    return render_template("dashboard.html")


@app.route("/api/config")
def api_config():
    return jsonify({
        "labels": labels,
        "alert_label": ALERT_LABEL,
        "alert_threshold": ALERT_THRESHOLD,
        "alert_cooldown_s": ALERT_COOLDOWN_S,
        "model": MODEL_PATH.name,
    })


@app.route("/api/live")
def api_live():
    now = time.time()
    devices = []
    with live_lock:
        for dev, st in live.items():
            if now - st["ts"] > DEVICE_TIMEOUT_S * 30:  # 5 分鐘未出現就不顯示
                continue
            recent = [t for t in st["frame_times"] if now - t <= 3]
            devices.append({
                "device": dev,
                "ts": st["ts"],
                "online": now - st["ts"] <= DEVICE_TIMEOUT_S,
                "fps": round(len(recent) / 3, 1),
                "probs": st["probs"],
                "latency_ms": round(st["latency_ms"], 1),
                "history": [{"ts": t, "p": p} for t, p in st["history"] if now - t <= 60],
            })
    devices.sort(key=lambda d: d["device"])
    return jsonify({"now": now, "devices": devices})


@app.route("/api/frame/<device>")
def api_frame(device):
    with live_lock:
        st = live.get(device)
        jpeg = st["jpeg"] if st else None
    if not jpeg:
        abort(404)
    return Response(jpeg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})


RANGES = {  # 範圍 → (秒數, 時間區間大小)
    "1h": (3600, 60),
    "6h": (6 * 3600, 5 * 60),
    "24h": (24 * 3600, 15 * 60),
    "7d": (7 * 86400, 2 * 3600),
}


@app.route("/api/stats")
def api_stats():
    span, bucket = RANGES.get(request.args.get("range", "1h"), RANGES["1h"])
    return jsonify(storage.stats(time.time() - span, bucket, labels, ALERT_LABEL))


@app.route("/api/events")
def api_events():
    limit = min(int(request.args.get("limit", 50)), 500)
    return jsonify(storage.events(limit))


@app.route("/snapshots/<path:name>")
def snapshot(name):
    return send_from_directory(storage.snapshot_dir, name)


@app.route("/api/export.csv")
def api_export():
    span, _ = RANGES.get(request.args.get("range", "24h"), RANGES["24h"])

    def generate():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "device", "top_label", "top_prob", *labels, "latency_ms"])
        for ts, device, top_label, top_prob, probs_json, latency in storage.iter_predictions(time.time() - span):
            probs = json.loads(probs_json)
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), device, top_label,
                        f"{top_prob:.4f}", *(f"{probs.get(lb, 0):.4f}" for lb in labels), f"{latency:.1f}"])
            if buf.tell() > 64 * 1024:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        yield buf.getvalue()

    filename = time.strftime("teachcam_%Y%m%d_%H%M%S.csv")
    return Response(
        ("﻿" + chunk if i == 0 else chunk for i, chunk in enumerate(generate())),  # BOM 讓 Excel 正確顯示中文
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"})


if __name__ == "__main__":
    # 0.0.0.0 讓同網段手機能連進來
    print("📊 儀表板：http://localhost:5000/")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
