"""
database.py — SQLite local store.

Schema matches §3.3.7.x sensor thresholds:
  temperature, humidity          — DHT22  (°C, %)
  ammonia_ppm, ammonia_raw       — MQ-137 converted + raw ADC
  sound_db,    sound_raw         — LM386  converted + raw ADC
  temp_status, hum_status,
  ammonia_status, sound_status   — 0=normal  1=warning  2=critical
  synced                         — 0=pending Supabase sync
"""

import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

import config

# ── Persistent connection ─────────────────────────────────────────────────────
_conn: sqlite3.Connection | None = None
_lock = threading.Lock()   # SQLite WAL allows concurrent reads; lock for writes


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous  = NORMAL;
            PRAGMA cache_size   = -8000;
            PRAGMA temp_store   = MEMORY;
        """)
    return _conn


def _parse_pen_position(node_id: str) -> tuple[str, str]:
    """Derive (pen, position) from node_id such as 'Pen1_Up' -> ('Pen1', 'Up')."""
    if "_" in node_id:
        pen, pos = node_id.split("_", 1)
        return pen, pos
    return ("Pen1" if node_id.lower().startswith("pen1") else
            "Pen2" if node_id.lower().startswith("pen2") else "Default"), node_id


# ── Schema ────────────────────────────────────────────────────────────────────
def init() -> None:
    conn = _get_conn()
    with _lock:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS nodes (
                node_id        TEXT    PRIMARY KEY,
                pen            TEXT    NOT NULL,
                position       TEXT    NOT NULL,
                camera_id      TEXT    NOT NULL,
                sensors        TEXT    NOT NULL DEFAULT 'DHT11,MQ-135,KY-038',
                last_seen_at   TEXT,
                total_readings INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS sensor_logs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                pen             TEXT    NOT NULL DEFAULT 'Default',
                node_id         TEXT    NOT NULL DEFAULT 'default',
                recorded_at     TEXT    NOT NULL
                                DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

                -- DHT11
                temperature     REAL,
                humidity        REAL,

                -- MQ-135
                ammonia_ppm     REAL,
                ammonia_raw     INTEGER,

                -- KY-038
                sound_db        REAL,
                sound_raw       INTEGER,

                -- Alert flags  0=normal  1=warning  2=critical
                temp_status     INTEGER NOT NULL DEFAULT 0,
                hum_status      INTEGER NOT NULL DEFAULT 0,
                ammonia_status  INTEGER NOT NULL DEFAULT 0,
                sound_status    INTEGER NOT NULL DEFAULT 0,

                synced          INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_recorded_at
                ON sensor_logs (recorded_at);
            CREATE INDEX IF NOT EXISTS idx_synced
                ON sensor_logs (synced);
            CREATE INDEX IF NOT EXISTS idx_ammonia_status
                ON sensor_logs (ammonia_status);
            CREATE INDEX IF NOT EXISTS idx_sound_status
                ON sensor_logs (sound_status);
        """)
        # Auto-migrate existing DBs that lack node_id or pen.
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(sensor_logs)").fetchall()
        }
        if "node_id" not in cols:
            conn.execute(
                "ALTER TABLE sensor_logs ADD COLUMN node_id TEXT NOT NULL DEFAULT 'default'"
            )
        if "pen" not in cols:
            conn.execute(
                "ALTER TABLE sensor_logs ADD COLUMN pen TEXT NOT NULL DEFAULT 'Default'"
            )
            conn.execute("""
                UPDATE sensor_logs
                SET pen = CASE
                    WHEN instr(node_id, '_') > 0 THEN substr(node_id, 1, instr(node_id, '_') - 1)
                    ELSE 'Default'
                END
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_node_recorded "
            "ON sensor_logs (node_id, recorded_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_pen_recorded "
            "ON sensor_logs (pen, recorded_at)"
        )

        # Register all configured ESP32 nodes in the nodes table.
        for nid in config.ESP32_NODE_IDS:
            pen, pos = _parse_pen_position(nid)
            cam_id = "tapo" if pen.lower() == "pen1" else "v380"
            conn.execute(
                """
                INSERT OR IGNORE INTO nodes (node_id, pen, position, camera_id)
                VALUES (?, ?, ?, ?)
                """,
                (nid, pen, pos, cam_id),
            )

        # Sync node last_seen_at and total_readings from existing sensor_logs.
        conn.execute("""
            UPDATE nodes
            SET last_seen_at = (
                    SELECT MAX(recorded_at) FROM sensor_logs s
                    WHERE s.node_id = nodes.node_id
                ),
                total_readings = (
                    SELECT COUNT(*) FROM sensor_logs s
                    WHERE s.node_id = nodes.node_id
                )
        """)

        # Helpful SQL views for inspecting all 6 nodes and per-pen averages.
        conn.executescript("""
            CREATE VIEW IF NOT EXISTS v_latest_by_node AS
            SELECT n.pen, n.node_id, n.position, n.camera_id, n.sensors,
                   s.recorded_at,
                   s.temperature, s.humidity,
                   s.ammonia_ppm, s.ammonia_raw,
                   s.sound_db, s.sound_raw,
                   s.temp_status, s.hum_status, s.ammonia_status, s.sound_status
            FROM nodes n
            LEFT JOIN sensor_logs s ON s.id = (
                SELECT MAX(id) FROM sensor_logs s2 WHERE s2.node_id = n.node_id
            )
            ORDER BY n.pen, n.node_id;

            CREATE VIEW IF NOT EXISTS v_pen_averages AS
            SELECT pen,
                   COUNT(DISTINCT node_id)       AS active_nodes,
                   ROUND(AVG(temperature), 2)    AS avg_temperature,
                   ROUND(AVG(humidity), 2)       AS avg_humidity,
                   ROUND(AVG(ammonia_ppm), 2)    AS avg_ammonia_ppm,
                   ROUND(AVG(sound_db), 2)       AS avg_sound_db,
                   MAX(recorded_at)              AS latest_at
            FROM v_latest_by_node
            WHERE recorded_at IS NOT NULL
            GROUP BY pen;
        """)
        conn.commit()
    print(f"[db] Ready → {config.DB_PATH}")


# ── Write ─────────────────────────────────────────────────────────────────────
def insert_reading(
    temperature:    float | None,
    humidity:       float | None,
    ammonia_ppm:    float | None,
    ammonia_raw:    int   | None,
    sound_db:       float | None,
    sound_raw:      int   | None,
    temp_status:    int,
    hum_status:     int,
    ammonia_status: int,
    sound_status:   int,
    recorded_at:    str | None = None,
    node_id:        str = "default",
) -> int:
    ts = recorded_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    nid = node_id or "default"
    pen, pos = _parse_pen_position(nid)
    cam_id = "tapo" if pen.lower() == "pen1" else "v380"
    conn = _get_conn()
    with _lock:
        cur = conn.execute(
            """
            INSERT INTO sensor_logs (
                pen, node_id, recorded_at,
                temperature, humidity,
                ammonia_ppm, ammonia_raw,
                sound_db,    sound_raw,
                temp_status, hum_status, ammonia_status, sound_status
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (pen, nid, ts,
             temperature, humidity,
             ammonia_ppm, ammonia_raw,
             sound_db,    sound_raw,
             temp_status, hum_status, ammonia_status, sound_status),
        )
        conn.execute(
            """
            INSERT INTO nodes (node_id, pen, position, camera_id, last_seen_at, total_readings)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(node_id) DO UPDATE SET
                last_seen_at   = excluded.last_seen_at,
                total_readings = total_readings + 1
            """,
            (nid, pen, pos, cam_id, ts),
        )
        conn.commit()
    return cur.lastrowid


# ── Read (for sync) ───────────────────────────────────────────────────────────
def get_unsynced(limit: int = config.SYNC_BATCH_SIZE) -> list[dict]:
    conn = _get_conn()
    with _lock:
        rows = conn.execute(
            """
            SELECT id, node_id, recorded_at,
                   temperature, humidity,
                   ammonia_ppm, ammonia_raw,
                   sound_db,    sound_raw,
                   temp_status, hum_status, ammonia_status, sound_status
            FROM   sensor_logs
            WHERE  synced = 0
            ORDER  BY id ASC
            LIMIT  ?
            """,
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def mark_synced(ids: list[int]) -> None:
    if not ids:
        return
    conn = _get_conn()
    placeholders = ",".join("?" * len(ids))
    with _lock:
        conn.execute(
            f"UPDATE sensor_logs SET synced = 1 WHERE id IN ({placeholders})",
            ids,
        )
        conn.commit()


# ── Stats ─────────────────────────────────────────────────────────────────────
def get_stats() -> dict:
    conn = _get_conn()
    with _lock:
        row = conn.execute("""
            SELECT
                COUNT(*)                                          AS total,
                SUM(CASE WHEN synced         = 0 THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN temp_status    > 0 THEN 1 ELSE 0 END) AS temp_alerts,
                SUM(CASE WHEN hum_status     > 0 THEN 1 ELSE 0 END) AS hum_alerts,
                SUM(CASE WHEN ammonia_status > 0 THEN 1 ELSE 0 END) AS ammonia_alerts,
                SUM(CASE WHEN sound_status   > 0 THEN 1 ELSE 0 END) AS sound_alerts
            FROM sensor_logs
        """).fetchone()
    return dict(row)


# ── Latest reading (for camera overlay) ──────────────────────────────────────
def get_latest() -> dict | None:
    conn = _get_conn()
    with _lock:
        row = conn.execute(
            """
            SELECT node_id, temperature, humidity,
                   ammonia_ppm, ammonia_raw, sound_db, sound_raw,
                   temp_status, hum_status, ammonia_status, sound_status,
                   recorded_at
            FROM   sensor_logs
            ORDER  BY id DESC
            LIMIT  1
            """
        ).fetchone()
    return dict(row) if row else None


def get_latest_by_node() -> dict[str, dict]:
    """Return the most recent reading per node_id."""
    conn = _get_conn()
    with _lock:
        rows = conn.execute(
            """
            SELECT s.node_id, s.temperature, s.humidity,
                   s.ammonia_ppm, s.ammonia_raw, s.sound_db, s.sound_raw,
                   s.temp_status, s.hum_status, s.ammonia_status, s.sound_status,
                   s.recorded_at
            FROM   sensor_logs s
            INNER JOIN (
                SELECT node_id, MAX(id) AS max_id
                FROM   sensor_logs
                GROUP  BY node_id
            ) latest ON s.id = latest.max_id
            ORDER BY s.node_id ASC
            """
        ).fetchall()
    return {row["node_id"]: dict(row) for row in rows}
