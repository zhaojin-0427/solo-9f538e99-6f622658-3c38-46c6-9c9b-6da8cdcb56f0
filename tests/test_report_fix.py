"""凭单回报修复专项测试：

1. 回报被退回（缺读数 / 越界步数 / 零步复测缺读数）时单据仍 open、进度读数不变，
   服务端返回“未入账 + 原因 + 录入保留可重提”提示，原单可补填重提；
2. SQLite 写锁占用：BUSY_TIMEOUT=0 时当场退回不跳 500；锁在等待窗口内释放时短等后入账；
3. 两个标签页（两个独立客户端）交错回报同一张单：只有一份入账，另一份幂等退回；
4. 详情页渲染供前端暂存/核对使用的数据岛与静态脚本；
5. report_draft.js 纯函数的 Node 单测（无 node 时 skip）。
"""

import json
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from wheel_release import create_app
from wheel_release import db as dbmod

from test_web import HAPPY_JSON, MID_READINGS, FINAL_READINGS, _readings


@pytest.fixture()
def app(tmp_path):
    application = create_app({
        "DATABASE": str(tmp_path / "report-fix.db"),
        "TESTING": True,
        "SECRET_KEY": "test-secret",
        "BUSY_TIMEOUT_MS": 5000,
    })
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def _open_order_with_permit(client, app, claim=2):
    oid = client.post("/orders", json=HAPPY_JSON).get_json()["id"]
    client.post(f"/orders/{oid}/permits", data={"claim": str(claim)})
    with app.app_context():
        pid = dbmod.get_open_permit(dbmod.get_db(), oid)["id"]
    return oid, pid


def _measurement_count(app):
    with app.app_context():
        return dbmod.get_db().execute(
            "SELECT COUNT(*) AS c FROM measurements"
        ).fetchone()["c"]


# ---------------------------------------------------------------------------
# 1. 退回补填：未入账时说明原因，单据/进度/读数全部保留，可原单重提
# ---------------------------------------------------------------------------

def test_report_rejected_missing_reading_keeps_permit_and_progress(app, client):
    oid, pid = _open_order_with_permit(client, app)

    # 故意漏一根辐条读数
    partial = _readings(range(1, 6), MID_READINGS[:5])
    resp = client.post(
        f"/permits/{pid}/report",
        data={"done": "2", **partial},
        follow_redirects=True,
    )
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200  # 不跳错误页，回到详情页提示
    assert "本次回报未入账" in page
    assert "不是有效数字" in page
    assert "已填步数、读数与备注均保留在本页" in page

    with app.app_context():
        db = dbmod.get_db()
        permit = dbmod.get_permit(db, pid)
        assert permit["status"] == "open" and permit["done"] is None
        assert dbmod.get_order(db, oid)["progress"] == 0
        # 没有新增任何测量行
        assert db.execute(
            "SELECT COUNT(*) AS c FROM measurements WHERE source='report'"
        ).fetchone()["c"] == 0

    # 原单重提（师傅主动补填）即可正常入账
    ok = client.post(
        f"/permits/{pid}/report",
        data={"done": "2", **_readings(range(1, 7), MID_READINGS)},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "回报成功" in ok
    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_order(db, oid)["progress"] == 2
        assert dbmod.get_permit(db, pid)["status"] == "reported"
        assert dbmod.latest_readings(db, oid) == {i: float(v) for i, v in zip(range(1, 7), MID_READINGS)}


def test_report_rejected_done_out_of_range_keeps_state(app, client):
    oid, pid = _open_order_with_permit(client, app, claim=2)

    resp = client.post(
        f"/permits/{pid}/report",
        data={"done": "3", **_readings(range(1, 7), MID_READINGS)},
        follow_redirects=True,
    )
    page = resp.get_data(as_text=True)
    assert "本次回报未入账" in page and "0～2" in page
    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_permit(db, pid)["status"] == "open"
        assert dbmod.get_order(db, oid)["progress"] == 0


def test_zero_step_recheck_rejected_then_resubmitted(app, client):
    """零步复测的回报被退回后，仍停在原单的回报表单（open 单不变），可补填重提。"""
    oid, pid = _open_order_with_permit(client, app, claim=2)

    # 零步复测但只填了部分读数 -> 退回
    resp = client.post(
        f"/permits/{pid}/report",
        data={"done": "0", **_readings(range(1, 3), MID_READINGS[:2])},
        follow_redirects=True,
    )
    page = resp.get_data(as_text=True)
    assert "本次回报未入账" in page
    # 页面仍是原单的回报表单，没有跳回领单步数
    assert 'id="report-panel"' in page
    assert 'data-permit-id="%d"' % pid in page
    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_open_permit(db, oid)["id"] == pid
        assert dbmod.get_order(db, oid)["progress"] == 0

    # 补齐全员读数后以零步复测重提：done=0 入账，进度仍为 0，读数更新为复测值
    recheck = [109, 107, 105, 111, 106, 108]
    ok = client.post(
        f"/permits/{pid}/report",
        data={"done": "0", **_readings(range(1, 7), recheck)},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "回报成功" in ok
    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_order(db, oid)["progress"] == 0
        assert dbmod.get_permit(db, pid)["status"] == "reported"
        assert dbmod.latest_readings(db, oid) == {i: float(v) for i, v in zip(range(1, 7), recheck)}


# ---------------------------------------------------------------------------
# 2. SQLite 忙（持写锁）：短等后仍忙则当场退回，不跳错误页，数据不变
# ---------------------------------------------------------------------------

def _busy_app(db_path: Path):
    return create_app({
        "DATABASE": str(db_path),
        "TESTING": True,
        "SECRET_KEY": "busy-secret",
        "BUSY_TIMEOUT_MS": 0,  # 不等待，立即退回，验证“当场退回”路径
    })


def test_report_busy_returns_gracefully_and_keeps_everything(tmp_path):
    db_path = tmp_path / "busy.db"
    app1 = _busy_app(db_path)
    c1 = app1.test_client()
    oid = c1.post("/orders", json=HAPPY_JSON).get_json()["id"]
    c1.post(f"/orders/{oid}/permits", data={"claim": "2"})
    with app1.app_context():
        pid = dbmod.get_open_permit(dbmod.get_db(), oid)["id"]

    # 另开一个连接并长期持有写锁（BEGIN IMMEDIATE 后不提交）
    locker = sqlite3.connect(str(db_path), timeout=0)
    locker.execute("PRAGMA busy_timeout = 0")
    locker.execute("BEGIN IMMEDIATE")
    try:
        app2 = _busy_app(db_path)
        c2 = app2.test_client()
        resp = c2.post(
            f"/permits/{pid}/report",
            data={"done": "2", **_readings(range(1, 7), MID_READINGS)},
            follow_redirects=True,
        )
        page = resp.get_data(as_text=True)
        assert resp.status_code == 200  # 不是 500 错误页
        assert "本次回报未入账" in page and "数据库正忙" in page
        assert "进度与读数均未改变" in page
        assert 'id="report-panel"' in page  # 仍停在原单回报表单
    finally:
        locker.rollback()
        locker.close()

    # 锁释放后，师傅主动重提即成功
    app3 = _busy_app(db_path)
    c3 = app3.test_client()
    ok = c3.post(
        f"/permits/{pid}/report",
        data={"done": "2", **_readings(range(1, 7), MID_READINGS)},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "回报成功" in ok
    app4 = _busy_app(db_path)
    with app4.app_context():
        db = dbmod.get_db()
        assert dbmod.get_order(db, oid)["progress"] == 2
        assert dbmod.get_permit(db, pid)["status"] == "reported"


def test_report_busy_short_wait_succeeds_when_lock_released(tmp_path):
    """锁在 busy_timeout 窗口内释放：短等后提交成功入账（不是退回）。"""
    import threading
    import time

    db_path = tmp_path / "short-wait.db"
    app = create_app({
        "DATABASE": str(db_path),
        "TESTING": True,
        "SECRET_KEY": "wait",
        "BUSY_TIMEOUT_MS": 3000,
    })
    client = app.test_client()
    oid = client.post("/orders", json={
        "code": "WO-WAIT",
        "spokes": [{"code": "S1", "t_min": 0, "t_max": 999, "initial": 100}],
        "steps": [{"name": "s1", "ranges": [[-1, 1]]}],
    }).get_json()["id"]
    client.post(f"/orders/{oid}/permits", data={"claim": "1"})
    with app.app_context():
        pid = dbmod.get_open_permit(dbmod.get_db(), oid)["id"]

    locker = sqlite3.connect(str(db_path), timeout=0, check_same_thread=False)
    locker.execute("PRAGMA busy_timeout = 0")
    locker.execute("BEGIN IMMEDIATE")

    def release_lock():
        time.sleep(0.5)
        locker.rollback()
        locker.close()

    threading.Thread(target=release_lock).start()
    t0 = time.monotonic()
    resp = client.post(f"/permits/{pid}/report", data={"done": "1", "reading_1": "101"})
    elapsed = time.monotonic() - t0
    assert resp.status_code == 303
    assert 0.4 < elapsed < 3  # 等了约 0.5s 后拿到锁，没有等到超时
    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_permit(db, pid)["status"] == "reported"
        assert dbmod.latest_readings(db, oid) == {1: 101.0}


def test_permit_create_busy_returns_gracefully(tmp_path):
    db_path = tmp_path / "busy-issue.db"
    app1 = _busy_app(db_path)
    c1 = app1.test_client()
    oid = c1.post("/orders", json=HAPPY_JSON).get_json()["id"]

    locker = sqlite3.connect(str(db_path), timeout=0)
    locker.execute("PRAGMA busy_timeout = 0")
    locker.execute("BEGIN IMMEDIATE")
    try:
        app2 = _busy_app(db_path)
        resp = app2.test_client().post(
            f"/orders/{oid}/permits", data={"claim": "1"}, follow_redirects=True
        )
        page = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert "放行单未受理" in page and "数据库正忙" in page
    finally:
        locker.rollback()
        locker.close()

    app3 = _busy_app(db_path)
    with app3.app_context():
        assert dbmod.get_open_permit(dbmod.get_db(), oid) is None


# ---------------------------------------------------------------------------
# 3. 两个标签页交错回报同一张单：一份入账，另一份未受理且进度/状态不变
# ---------------------------------------------------------------------------

def test_two_tabs_interleaved_report_only_one_accepted(tmp_path):
    db_path = tmp_path / "interleave.db"
    app1 = create_app({"DATABASE": str(db_path), "TESTING": True, "SECRET_KEY": "a"})
    tab_a = app1.test_client()
    oid = tab_a.post("/orders", json=HAPPY_JSON).get_json()["id"]
    tab_a.post(f"/orders/{oid}/permits", data={"claim": "2"})
    with app1.app_context():
        pid = dbmod.get_open_permit(dbmod.get_db(), oid)["id"]

    # 另一标签页（另一 app/客户端指向同一 SQLite 卷）打开同一张单
    app2 = create_app({"DATABASE": str(db_path), "TESTING": True, "SECRET_KEY": "b"})
    tab_b = app2.test_client()
    page_b = tab_b.get(f"/orders/{oid}").get_data(as_text=True)
    assert 'data-permit-id="%d"' % pid in page_b

    # A 页先回报成功
    ok = tab_a.post(
        f"/permits/{pid}/report",
        data={"done": "2", "note": "A 页先报", **_readings(range(1, 7), MID_READINGS)},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "回报成功" in ok

    # B 页用自己的录入再提：未受理，原进度/实测不变，提示去核对面板
    stale_resp = tab_b.post(
        f"/permits/{pid}/report",
        data={"done": "1", "note": "B 页晚到", **_readings(range(1, 7), FINAL_READINGS)},
    )
    assert stale_resp.status_code == 303
    # 重定向锚点指向核对区（面板由前端用本页草稿渲染）
    assert f"reconcile-{pid}" in stale_resp.headers["Location"]
    stale = tab_b.get(stale_resp.headers["Location"].split("#", 1)[0]).get_data(as_text=True)
    assert "本次回报未入账" in stale
    assert "已回报过" in stale
    assert "旧单重报不改变读数与进度" in stale

    # 数据库只认 A 页那份
    app3 = create_app({"DATABASE": str(db_path), "TESTING": True, "SECRET_KEY": "c"})
    with app3.app_context():
        db = dbmod.get_db()
        permit = dbmod.get_permit(db, pid)
        assert permit["status"] == "reported" and permit["done"] == 2
        report = json.loads(permit["report_json"])
        assert report["note"] == "A 页先报"
        assert dbmod.get_order(db, oid)["progress"] == 2
        assert dbmod.latest_readings(db, oid) == {
            i: float(v) for i, v in zip(range(1, 7), MID_READINGS)
        }
        assert db.execute(
            "SELECT COUNT(*) AS c FROM measurements WHERE source='report'"
        ).fetchone()["c"] == 6  # 没有第二份测量写入


# ---------------------------------------------------------------------------
# 4. 详情页数据岛 / 静态脚本：前端暂存与核对所需数据齐全
# ---------------------------------------------------------------------------

def test_detail_page_contains_draft_data_island_and_script(app, client):
    oid, pid = _open_order_with_permit(client, app)
    page = client.get(f"/orders/{oid}").get_data(as_text=True)

    m = re.search(
        r'<script type="application/json" id="report-state-data">(.*?)</script>',
        page, re.S,
    )
    assert m, "缺少 report-state-data 数据岛"
    state = json.loads(m.group(1))
    assert {s["id"] for s in state["spokes"]} == set(range(1, 7))
    permit_state = next(p for p in state["permits"] if p["id"] == pid)
    assert permit_state["status"] == "open" and permit_state["report"] is None
    assert "report_draft.js" in page

    # 回报后数据岛带已入账回报，供核对面板比对
    client.post(
        f"/permits/{pid}/report",
        data={"done": "2", "note": "入账备注", **_readings(range(1, 7), MID_READINGS)},
        follow_redirects=True,
    )
    page2 = client.get(f"/orders/{oid}").get_data(as_text=True)
    state2 = json.loads(
        re.search(
            r'<script type="application/json" id="report-state-data">(.*?)</script>',
            page2, re.S,
        ).group(1)
    )
    reported = next(p for p in state2["permits"] if p["id"] == pid)
    assert reported["status"] == "reported"
    assert reported["report"]["done"] == 2
    assert reported["report"]["note"] == "入账备注"
    assert reported["report"]["readings"]["1"] == MID_READINGS[0]


# ---------------------------------------------------------------------------
# 5. 前端纯函数的 Node 单测（sessionStorage 隔离、草稿比对、核对模型）
# ---------------------------------------------------------------------------

def test_report_draft_js_node_unit():
    node = shutil.which("node")
    if not node:
        pytest.skip("环境无 node，跳过前端 JS 单测")
    script = Path(__file__).resolve().parent
    target = script.parent / "wheel_release" / "static" / "report_draft.js"

    # 直接内联一个内存 storage 实现，避免依赖浏览器 API
    harness = r"""
const assert = require('assert');
const path = require('path');
const M = require(process.env.TARGET_JS);

class MemoryStorage {
  constructor() { this._m = new Map(); }
  getItem(k) { return this._m.has(k) ? this._m.get(k) : null; }
  setItem(k, v) { this._m.set(k, String(v)); }
  removeItem(k) { this._m.delete(k); }
  get length() { return this._m.size; }
  key(i) { return Array.from(this._m.keys())[i]; }
}

// 1) 两个标签页各自的 tabId 与草稿互不干扰
const storeA = new MemoryStorage();
const storeB = new MemoryStorage();
const idA = M.ensureTabId(storeA);
const idB = M.ensureTabId(storeB);
assert.notStrictEqual(idA, idB);
assert.strictEqual(M.ensureTabId(storeA), idA); // 同一页刷新后 tabId 不变

const draft = {
  permitId: 7, permitNo: 'RP-X', claim: 2, done: '1', note: '本页备注',
  readings: { '1': '112', '2': '107.5' }, savedAt: new Date().toISOString(),
};
M.writeDraft(storeA, idA, draft);
assert.strictEqual(M.readDraft(storeB, idB, 7), null); // B 页读不到 A 页草稿
const back = M.readDraft(storeA, idA, 7);
assert.strictEqual(back.done, '1');
assert.strictEqual(back.readings['2'], '107.5');

// 2) 草稿与入账回报：数值容差比较、步数/备注差异
const reportSame = { done: 1, note: '本页备注', readings: { '1': 112, '2': 107.5 } };
assert.strictEqual(M.draftMatchesReport(draft, reportSame), true);
const reportFloat = { done: 1, note: '本页备注', readings: { '1': '112.0000000001', '2': '107.5' } };
assert.strictEqual(M.draftMatchesReport(draft, reportFloat), true);
const reportOther = { done: 2, note: '另一端', readings: { '1': 115, '2': 110 } };
assert.strictEqual(M.draftMatchesReport(draft, reportOther), false);

// 3) 核对模型：逐辐条对齐、标记差异
const permit = {
  id: 7, permitNo: 'RP-X', claim: 2, startProgress: 0, status: 'reported',
  done: 2, report: reportOther,
};
const spokes = [{ id: 1, code: 'S1' }, { id: 2, code: 'S2' }];
const model = M.buildReconciliation(draft, permit, spokes);
assert.strictEqual(model.permitNo, 'RP-X');
assert.strictEqual(model.draftDone, '1');
assert.strictEqual(model.acceptedDone, '2');
assert.strictEqual(model.rows.length, 2);
assert.strictEqual(model.rows[0].code, 'S1');
assert.strictEqual(model.rows[0].draft, '112');
assert.strictEqual(model.rows[0].accepted, '115');
assert.strictEqual(model.rows[0].same, false);

// 4) 清除草稿后读不到；HTML 转义
M.removeDraft(storeA, idA, 7);
assert.strictEqual(M.readDraft(storeA, idA, 7), null);
assert.strictEqual(M.escapeHtml('<b>"&"'), '&lt;b&gt;&quot;&amp;&quot;');

// 5) 同页成功入账后（内容一致）静默清除路径由 draftMatchesReport 保证
M.writeDraft(storeA, idA, draft);
assert.strictEqual(M.draftMatchesReport(M.readDraft(storeA, idA, 7), reportSame), true);

console.log('report_draft.js node unit OK');
"""
    env = dict(**dict(), TARGET_JS=str(target))
    proc = subprocess.run(
        [node, "-e", harness],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"node 单测失败:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "report_draft.js node unit OK" in proc.stdout
