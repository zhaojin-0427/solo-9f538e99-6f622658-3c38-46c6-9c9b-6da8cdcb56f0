"""SQLite 持久化层：工单、辐条、步骤、增减区间、测量、放行单。"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
from datetime import datetime
from typing import Any, Mapping

from flask import current_app, g

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    progress INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS spokes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    code TEXT NOT NULL,
    t_min REAL NOT NULL,
    t_max REAL NOT NULL,
    initial_reading REAL NOT NULL,
    UNIQUE(order_id, position)
);

CREATE TABLE IF NOT EXISTS steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    UNIQUE(order_id, seq)
);

CREATE TABLE IF NOT EXISTS step_effects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    step_id INTEGER NOT NULL REFERENCES steps(id) ON DELETE CASCADE,
    spoke_id INTEGER NOT NULL REFERENCES spokes(id) ON DELETE CASCADE,
    d_low REAL NOT NULL,
    d_high REAL NOT NULL,
    UNIQUE(step_id, spoke_id)
);

CREATE TABLE IF NOT EXISTS permits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    permit_no TEXT NOT NULL UNIQUE,
    claim INTEGER NOT NULL,
    start_progress INTEGER NOT NULL,
    baseline_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','reported')),
    done INTEGER,
    report_json TEXT,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    reported_at TEXT
);

-- 同一工单最多一张未回报放行单（数据库层兜底）
CREATE UNIQUE INDEX IF NOT EXISTS ux_permits_one_open
    ON permits(order_id) WHERE status = 'open';

CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
    spoke_id INTEGER NOT NULL REFERENCES spokes(id) ON DELETE CASCADE,
    progress INTEGER NOT NULL,
    reading REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'report' CHECK (source IN ('initial','report')),
    permit_id INTEGER REFERENCES permits(id) ON DELETE SET NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS ix_measurements_order_spoke
    ON measurements(order_id, spoke_id, progress, id);

CREATE INDEX IF NOT EXISTS ix_permits_order ON permits(order_id, id);
"""


def init_db(path: str) -> None:
    """创建（或校验）数据库文件与表结构。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DATABASE"])
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # SQLite 写锁冲突时先短等（毫秒）；超时仍拿不到锁则由路由当场退回，
        # 而不是抛出 500 错误页。设为 0 表示不等待、立即退回。
        # PRAGMA 不接受绑定参数，这里经 int() 强转后内插，无注入面
        conn.execute(
            f"PRAGMA busy_timeout = {int(current_app.config.get('BUSY_TIMEOUT_MS', 5000))}"
        )
        g.db = conn
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def get_order(db: sqlite3.Connection, order_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM work_orders WHERE id = ?", (order_id,)).fetchone()


def get_order_by_code(db: sqlite3.Connection, code: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM work_orders WHERE code = ?", (code,)).fetchone()


def list_orders(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM work_orders ORDER BY id DESC"
    ).fetchall()


def get_spokes(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM spokes WHERE order_id = ? ORDER BY position, id",
        (order_id,),
    ).fetchall()


def get_steps(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM steps WHERE order_id = ? ORDER BY seq",
        (order_id,),
    ).fetchall()


def get_effects(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT s.seq AS step_seq, e.spoke_id AS spoke_id,
               e.d_low AS d_low, e.d_high AS d_high
        FROM step_effects e
        JOIN steps s ON s.id = e.step_id
        WHERE s.order_id = ?
        ORDER BY s.seq, e.spoke_id
        """,
        (order_id,),
    ).fetchall()


def latest_readings(db: sqlite3.Connection, order_id: int) -> dict[int, float]:
    """每根辐条取进度最大、id 最大的那条测量作为当前读数。"""
    rows = db.execute(
        """
        SELECT spoke_id, reading, progress, id
        FROM measurements WHERE order_id = ?
        ORDER BY progress ASC, id ASC
        """,
        (order_id,),
    ).fetchall()
    latest: dict[int, tuple[int, int, float]] = {}
    for r in rows:
        sid = int(r["spoke_id"])
        cur = latest.get(sid)
        key = (int(r["progress"]), int(r["id"]))
        if cur is None or key >= (cur[0], cur[1]):
            latest[sid] = (key[0], key[1], float(r["reading"]))
    return {sid: v[2] for sid, v in latest.items()}


def get_open_permit(db: sqlite3.Connection, order_id: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM permits WHERE order_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
        (order_id,),
    ).fetchone()


def get_permit(db: sqlite3.Connection, permit_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM permits WHERE id = ?", (permit_id,)).fetchone()


def list_permits(db: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM permits WHERE order_id = ? ORDER BY id DESC",
        (order_id,),
    ).fetchall()


def list_measurements(db: sqlite3.Connection, order_id: int, limit: int = 12) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT m.*, p.permit_no AS permit_no
        FROM measurements m
        LEFT JOIN permits p ON p.id = m.permit_id
        WHERE m.order_id = ?
        ORDER BY m.id DESC
        LIMIT ?
        """,
        (order_id, limit),
    ).fetchall()


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------

def create_order(db: sqlite3.Connection, data: Mapping[str, Any]) -> int:
    """按规范化的工单数据建单。

    data 结构：
      code, title,
      spokes: [{"code","t_min","t_max","initial"}],
      steps:  [{"seq","name","ranges": [[d_low,d_high], ... 与 spokes 对齐]}]
    """
    code = str(data["code"]).strip()
    title = str(data.get("title", "") or "").strip()
    spokes = list(data["spokes"])
    steps = sorted(data["steps"], key=lambda s: int(s["seq"]))

    cur = db.execute(
        "INSERT INTO work_orders (code, title, progress) VALUES (?, ?, 0)",
        (code, title or code),
    )
    order_id = int(cur.lastrowid)

    spoke_ids: list[int] = []
    for pos, sp in enumerate(spokes):
        cur = db.execute(
            """
            INSERT INTO spokes (order_id, position, code, t_min, t_max, initial_reading)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                pos,
                str(sp["code"]).strip() or f"S{pos + 1}",
                float(sp["t_min"]),
                float(sp["t_max"]),
                float(sp["initial"]),
            ),
        )
        spoke_ids.append(int(cur.lastrowid))
        # 初测读数作为 progress=0 的测量记录
        db.execute(
            """
            INSERT INTO measurements (order_id, spoke_id, progress, reading, source, note)
            VALUES (?, ?, 0, ?, 'initial', '工单录入初测')
            """,
            (order_id, spoke_ids[-1], float(sp["initial"])),
        )

    for step in steps:
        seq = int(step["seq"])
        cur = db.execute(
            "INSERT INTO steps (order_id, seq, name) VALUES (?, ?, ?)",
            (order_id, seq, str(step.get("name") or f"第{seq}步").strip()),
        )
        step_id = int(cur.lastrowid)
        ranges = step.get("ranges") or []
        for i, spoke_id in enumerate(spoke_ids):
            low, high = ranges[i] if i < len(ranges) else (0.0, 0.0)
            db.execute(
                """
                INSERT INTO step_effects (step_id, spoke_id, d_low, d_high)
                VALUES (?, ?, ?, ?)
                """,
                (step_id, spoke_id, float(low), float(high)),
            )

    db.commit()
    return order_id


def _new_permit_no(db: sqlite3.Connection) -> str:
    ts = datetime.now().strftime("%m%d%H%M%S")
    for _ in range(5):
        no = f"RP-{ts}-{secrets.token_hex(2).upper()}"
        exists = db.execute("SELECT 1 FROM permits WHERE permit_no = ?", (no,)).fetchone()
        if not exists:
            return no
    return f"RP-{ts}-{secrets.token_hex(4).upper()}"


def create_permit(
    db: sqlite3.Connection,
    *,
    order_id: int,
    claim: int,
    start_progress: int,
    baseline: Mapping[int, float],
) -> int:
    permit_no = _new_permit_no(db)
    cur = db.execute(
        """
        INSERT INTO permits (order_id, permit_no, claim, start_progress, baseline_json, status)
        VALUES (?, ?, ?, ?, ?, 'open')
        """,
        (
            order_id,
            permit_no,
            int(claim),
            int(start_progress),
            json.dumps({str(k): float(v) for k, v in baseline.items()}, ensure_ascii=False),
        ),
    )
    db.commit()
    return int(cur.lastrowid)


class PermitAlreadyReported(RuntimeError):
    """放行单已被回报（并发或重复提交时的兜底）。"""


def report_permit(
    db: sqlite3.Connection,
    *,
    permit_id: int,
    done: int,
    readings: Mapping[int, float],
    note: str = "",
) -> None:
    """回报一张 open 放行单：更新单据、写入实测、推进工单进度。

    使用 ``WHERE status='open'`` 的条件更新保证重复/并发回报只生效一次。
    """
    permit = get_permit(db, permit_id)
    if permit is None:
        raise KeyError(permit_id)
    order_id = int(permit["order_id"])
    new_progress = int(permit["start_progress"]) + int(done)
    report_json = json.dumps(
        {"done": int(done), "readings": {str(k): float(v) for k, v in readings.items()},
         "note": note},
        ensure_ascii=False,
    )
    cur = db.execute(
        """
        UPDATE permits
        SET status = 'reported', done = ?, report_json = ?, note = ?,
            reported_at = datetime('now','localtime')
        WHERE id = ? AND status = 'open'
        """,
        (int(done), report_json, note, permit_id),
    )
    if cur.rowcount == 0:
        db.rollback()
        raise PermitAlreadyReported(f"permit {permit_id} already reported")

    for spoke_id, reading in readings.items():
        db.execute(
            """
            INSERT INTO measurements
                (order_id, spoke_id, progress, reading, source, permit_id, note)
            VALUES (?, ?, ?, ?, 'report', ?, ?)
            """,
            (order_id, int(spoke_id), new_progress, float(reading), permit_id, note),
        )
    db.execute(
        """
        UPDATE work_orders
        SET progress = ?, updated_at = datetime('now','localtime')
        WHERE id = ?
        """,
        (new_progress, order_id),
    )
    db.commit()
