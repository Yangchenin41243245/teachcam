# storage.py — SQLite 紀錄（背景執行緒寫入，不拖慢 /predict）
import json
from contextlib import closing
import queue
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL    NOT NULL,
    device      TEXT    NOT NULL,
    top_label   TEXT    NOT NULL,
    top_prob    REAL    NOT NULL,
    probs       TEXT    NOT NULL,   -- JSON: {label: prob}
    latency_ms  REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pred_ts ON predictions(ts);

CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    device    TEXT NOT NULL,
    label     TEXT NOT NULL,
    prob      REAL NOT NULL,
    snapshot  TEXT              -- 相對於 snapshots 目錄的檔名
);
CREATE INDEX IF NOT EXISTS idx_evt_ts ON events(ts);
"""


class Storage:
    def __init__(self, db_path: Path, snapshot_dir: Path):
        self.db_path = db_path
        self.snapshot_dir = snapshot_dir
        db_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_dir.mkdir(parents=True, exist_ok=True)

        with closing(self._connect()) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

        self._q: "queue.Queue[tuple]" = queue.Queue(maxsize=10000)
        threading.Thread(target=self._writer, daemon=True, name="db-writer").start()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    # ── 寫入（非阻塞） ───────────────────────────────────────
    def add_prediction(self, ts, device, probs: dict, latency_ms):
        top_label = max(probs, key=probs.get)
        self._put(("pred", (ts, device, top_label, probs[top_label],
                            json.dumps(probs), latency_ms)))

    def add_event(self, ts, device, label, prob, jpeg: bytes | None):
        self._put(("event", (ts, device, label, prob, jpeg)))

    def _put(self, item):
        try:
            self._q.put_nowait(item)
        except queue.Full:
            pass  # 寧可丟紀錄也不要卡住推論

    def _writer(self):
        conn = self._connect()
        while True:
            items = [self._q.get()]
            # 一次取完佇列中的資料，批次寫入
            while len(items) < 500:
                try:
                    items.append(self._q.get_nowait())
                except queue.Empty:
                    break
            try:
                with conn:
                    for kind, row in items:
                        if kind == "pred":
                            conn.execute(
                                "INSERT INTO predictions (ts, device, top_label, top_prob, probs, latency_ms)"
                                " VALUES (?,?,?,?,?,?)", row)
                        else:
                            ts, device, label, prob, jpeg = row
                            name = None
                            if jpeg:
                                name = time.strftime("%Y%m%d_%H%M%S", time.localtime(ts)) \
                                    + f"_{int(ts * 1000) % 1000:03d}_{device.replace(':', '-')}.jpg"
                                (self.snapshot_dir / name).write_bytes(jpeg)
                            conn.execute(
                                "INSERT INTO events (ts, device, label, prob, snapshot) VALUES (?,?,?,?,?)",
                                (ts, device, label, prob, name))
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ 寫入資料庫失敗：{e}")

    # ── 查詢 ─────────────────────────────────────────────────
    def stats(self, since: float, bucket_s: int, labels: list[str], alert_label: str):
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT CAST(ts / ? AS INTEGER) * ? AS b, top_label, COUNT(*) AS n"
                " FROM predictions WHERE ts >= ? GROUP BY b, top_label ORDER BY b",
                (bucket_s, bucket_s, since)).fetchall()
            evt_rows = conn.execute(
                "SELECT CAST(ts / ? AS INTEGER) * ? AS b, COUNT(*) AS n"
                " FROM events WHERE ts >= ? GROUP BY b", (bucket_s, bucket_s, since)).fetchall()
            summary = conn.execute(
                "SELECT COUNT(*) AS frames, AVG(top_prob) AS avg_conf, AVG(latency_ms) AS avg_latency,"
                " COUNT(DISTINCT device) AS devices"
                " FROM predictions WHERE ts >= ?", (since,)).fetchone()
            n_events = conn.execute(
                "SELECT COUNT(*) FROM events WHERE ts >= ?", (since,)).fetchone()[0]
            hist_rows = conn.execute(
                "SELECT MIN(CAST(top_prob * 10 AS INTEGER), 9) AS bin, COUNT(*) AS n"
                " FROM predictions WHERE ts >= ? GROUP BY bin", (since,)).fetchall()

        # 補齊沒有資料的時間區間，讓圖表時間軸連續
        start = int(since // bucket_s) * bucket_s
        end = int(time.time() // bucket_s) * bucket_s
        buckets = list(range(start, end + 1, bucket_s))
        idx = {b: i for i, b in enumerate(buckets)}
        series = {lb: [0] * len(buckets) for lb in labels}
        for r in rows:
            if r["b"] in idx and r["top_label"] in series:
                series[r["top_label"]][idx[r["b"]]] = r["n"]
        alerts = [0] * len(buckets)
        for r in evt_rows:
            if r["b"] in idx:
                alerts[idx[r["b"]]] = r["n"]
        totals = {lb: sum(v) for lb, v in series.items()}
        hist = [0] * 10
        for r in hist_rows:
            hist[r["bin"]] = r["n"]

        frames = summary["frames"] or 0
        return {
            "bucket_s": bucket_s,
            "buckets": buckets,
            "series": series,
            "alerts": alerts,
            "totals": totals,
            "confidence_hist": hist,
            "summary": {
                "frames": frames,
                "devices": summary["devices"] or 0,
                "avg_conf": summary["avg_conf"],
                "avg_latency_ms": summary["avg_latency"],
                "events": n_events,
                "alert_ratio": (totals.get(alert_label, 0) / frames) if frames else None,
            },
        }

    def events(self, limit: int = 50):
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, ts, device, label, prob, snapshot FROM events ORDER BY ts DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    def iter_predictions(self, since: float):
        conn = self._connect()
        try:
            yield from conn.execute(
                "SELECT ts, device, top_label, top_prob, probs, latency_ms"
                " FROM predictions WHERE ts >= ? ORDER BY ts", (since,))
        finally:
            conn.close()
