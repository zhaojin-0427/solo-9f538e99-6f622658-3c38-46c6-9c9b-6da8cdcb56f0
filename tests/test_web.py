"""Flask 路由 + SQLite 全流程测试。"""

import re

import pytest

from wheel_release import create_app
from wheel_release import db as dbmod


@pytest.fixture()
def app(tmp_path):
    application = create_app({
        "DATABASE": str(tmp_path / "web-test.db"),
        "TESTING": True,
        "SECRET_KEY": "test-secret",
    })
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def _oid_from_redirect(resp):
    return int(re.search(r"/orders/(\d+)", resp.headers["Location"]).group(1))


def _readings(ids, values):
    return {f"reading_{sid}": v for sid, v in zip(ids, values)}


# ---------------------------------------------------------------------------
# 基础页面 / 健康检查
# ---------------------------------------------------------------------------

def test_healthz_and_index_empty(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    page = client.get("/").get_data(as_text=True)
    assert "录入新工单" in page and "还没有工单" in page
    assert client.get("/orders/9999").status_code == 404


def test_new_form_renders_matrix_and_sample_button(client):
    page = client.get("/orders/new?spokes=3&steps=2").get_data(as_text=True)
    assert 'name="spoke_code_0"' in page
    assert 'name="eff_2_2_hi"' in page  # 第 2 步、第 3 根辐条
    assert "填入推荐示例" in page


# ---------------------------------------------------------------------------
# JSON 建单 + 正常闭环：开单 -> 少领早回报 -> 旧单重报无效 -> 再开单领完
# ---------------------------------------------------------------------------

HAPPY_JSON = {
    "code": "WO-TEST-HAPPY",
    "title": "闭环测试单",
    "spokes": [
        {"code": "S1", "t_min": 90, "t_max": 125, "initial": 110},
        {"code": "S2", "t_min": 90, "t_max": 125, "initial": 108},
        {"code": "S3", "t_min": 90, "t_max": 125, "initial": 104},
        {"code": "S4", "t_min": 95, "t_max": 130, "initial": 112},
        {"code": "S5", "t_min": 90, "t_max": 125, "initial": 106},
        {"code": "S6", "t_min": 90, "t_max": 125, "initial": 107},
    ],
    "steps": [
        {"name": "步1", "ranges": [[-6, 2], [-4, 4], [-2, 6], [-5, 1], [-3, 3], [-4, 5]]},
        {"name": "步2", "ranges": [[-3, 5], [-5, 2], [-4, 4], [-2, 6], [-6, 2], [-3, 3]]},
        {"name": "步3", "ranges": [[-8, 4], [-6, 6], [-6, 3], [-5, 8], [-4, 7], [-7, 4]]},
        {"name": "步4", "ranges": [[-2, 2], [-2, 2], [-1, 2], [-3, 1], [-2, 3], [-2, 2]]},
    ],
}

MID_READINGS = [112, 107, 108, 115, 104, 105]  # 完成前 2 步后的实测，重算 K=2
FINAL_READINGS = [115, 110, 112, 120, 108, 110]


def test_full_happy_loop_with_stale_report_idempotent(app, client):
    r = client.post("/orders", json=HAPPY_JSON)
    assert r.status_code == 201, r.get_data(as_text=True)
    oid = r.get_json()["id"]

    plan = client.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan["max_k"] == 4 and plan["state"] == "releasable"

    # 发一张领 2 步的放行单（少领早复测）
    r = client.post(f"/orders/{oid}/permits", data={"claim": "2"})
    assert r.status_code == 303
    with app.app_context():
        db = dbmod.get_db()
        permit = dbmod.get_open_permit(db, oid)
        assert permit is not None and permit["claim"] == 2
        pid = permit["id"]

    # 同一工单再开单被拒（页面提示 + 数据库唯一索引兜底）
    dup = client.post(f"/orders/{oid}/permits", data={"claim": "1"}, follow_redirects=True)
    assert "已有一张未回报的放行单" in dup.get_data(as_text=True)
    with app.app_context():
        assert dbmod.get_open_permit(dbmod.get_db(), oid)["id"] == pid

    # 凭单回报：完成 2 步 + 实测
    form = {"done": "2", **_readings(range(1, 7), MID_READINGS)}
    resp = client.post(f"/permits/{pid}/report", data=form, follow_redirects=True)
    assert resp.status_code == 200
    page = resp.get_data(as_text=True)
    assert "进度推进到第 2 步" in page and "最多可连做 2 步" in page

    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_order(db, oid)["progress"] == 2
        latest = dbmod.latest_readings(db, oid)
        assert [latest[i] for i in range(1, 7)] == MID_READINGS
        rep = dbmod.get_permit(db, pid)
        assert rep["status"] == "reported" and rep["done"] == 2
        # 初测 6 条 + 回报 6 条
        assert db.execute("SELECT COUNT(*) AS c FROM measurements").fetchone()["c"] == 12

    # 旧单重报：伪造另一组读数与 done=0，必须幂等忽略
    stale = client.post(
        f"/permits/{pid}/report",
        data={"done": "0", **_readings(range(1, 7), [1.0] * 6)},
        follow_redirects=True,
    )
    stale_page = stale.get_data(as_text=True)
    assert "旧单重报不改变读数与进度" in stale_page
    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_order(db, oid)["progress"] == 2
        latest = dbmod.latest_readings(db, oid)
        assert [latest[i] for i in range(1, 7)] == MID_READINGS
        assert db.execute("SELECT COUNT(*) AS c FROM measurements").fetchone()["c"] == 12

    # 从实测重算：剩余 3、4 步，K=2
    plan2 = client.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan2["progress"] == 2 and plan2["max_k"] == 2
    assert [p["seq"] for p in plan2["prefixes"]] == [3, 4]

    # 一次领完剩余 2 步并回报完工
    r = client.post(f"/orders/{oid}/permits", data={"claim": "2"})
    assert r.status_code == 303
    with app.app_context():
        pid2 = dbmod.get_open_permit(dbmod.get_db(), oid)["id"]
    done = client.post(
        f"/permits/{pid2}/report",
        data={"done": "2", **_readings(range(1, 7), FINAL_READINGS)},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "全部完成" in done
    plan3 = client.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan3["state"] == "done" and plan3["progress"] == 4

    detail = client.get(f"/orders/{oid}").get_data(as_text=True)
    assert "工单已完工" in detail
    assert "WO-TEST-HAPPY" in detail


# ---------------------------------------------------------------------------
# 回报后变为 K=0：保留读数 + 指出可能越限辐条 + 无法开新单
# ---------------------------------------------------------------------------

RISK_AFTER_REPORT = {
    "code": "WO-RISK-AFTER",
    "title": "回报后越限",
    "spokes": [
        {"code": "X", "t_min": 100, "t_max": 140, "initial": 120},
        {"code": "Y", "t_min": 100, "t_max": 140, "initial": 120},
    ],
    "steps": [
        # 第一步 X 的最不利减量 -18：首前缀端点 102 仍在 [100,140] 内，
        # 但累加第二步 -6 后前缀2 下端 96 越限 -> 初始 K=1
        {"name": "第一步", "ranges": [[-18, 2], [-2, 2]]},
        # 回报实测 X=103 后，仅剩第二步：103-6=97 越限 -> K=0
        {"name": "第二步", "ranges": [[-6, 2], [-2, 2]]},
    ],
}


def test_blocked_after_report_keeps_readings_and_flags_spokes(app, client):
    oid = client.post("/orders", json=RISK_AFTER_REPORT).get_json()["id"]
    plan = client.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan["max_k"] == 1  # 第 2 步最坏会让 X 越限，先只放 1 步

    client.post(f"/orders/{oid}/permits", data={"claim": "1"})
    with app.app_context():
        pid = dbmod.get_open_permit(dbmod.get_db(), oid)["id"]

    client.post(
        f"/permits/{pid}/report",
        data={"done": "1", "reading_1": "103", "reading_2": "120"},
        follow_redirects=True,
    )

    plan2 = client.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan2["state"] == "blocked" and plan2["max_k"] == 0
    risk_codes = {r["code"]: r for r in plan2["risks"]}
    assert "X" in risk_codes
    assert risk_codes["X"]["projected"] == 97  # 103 + (-6)
    assert risk_codes["X"]["prefix_k"] == 1

    page = client.get(f"/orders/{oid}").get_data(as_text=True)
    assert "可能越限的辐条" in page
    assert "暂不能发放新的放行单" in page
    assert "X" in page and "97" in page

    # 读数与进度保留
    with app.app_context():
        db = dbmod.get_db()
        assert dbmod.get_order(db, oid)["progress"] == 1
        assert dbmod.latest_readings(db, oid) == {1: 103.0, 2: 120.0}
        assert dbmod.get_open_permit(db, oid) is None

    # 直接 POST 开单也被服务端拒绝
    denied = client.post(f"/orders/{oid}/permits", data={"claim": "1"}, follow_redirects=True)
    assert "最多只能连做 0 步" in denied.get_data(as_text=True)
    with app.app_context():
        assert dbmod.get_open_permit(dbmod.get_db(), oid) is None


# ---------------------------------------------------------------------------
# 一键示例：风险示例首屏即预警
# ---------------------------------------------------------------------------

def test_risk_sample_page_and_reject_permit(app, client):
    resp = client.post("/orders/sample", data={"scenario": "risk"})
    assert resp.status_code == 303
    oid = _oid_from_redirect(resp)
    plan = client.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan["max_k"] == 0
    page = client.get(f"/orders/{oid}").get_data(as_text=True)
    assert "可能越限的辐条" in page
    assert "A1" in page and "A2" in page
    denied = client.post(f"/orders/{oid}/permits", data={"claim": "1"}, follow_redirects=True)
    assert "最多只能连做 0 步" in denied.get_data(as_text=True)
    with app.app_context():
        assert dbmod.get_open_permit(dbmod.get_db(), oid) is None
        latest = dbmod.latest_readings(dbmod.get_db(), oid)
        assert latest[1] == 103.0 and latest[2] == 137.0


def test_sample_endpoint_idempotent_code(app, client):
    r1 = client.post("/orders/sample", data={"scenario": "happy"})
    oid1 = _oid_from_redirect(r1)
    r2 = client.post("/orders/sample", data={"scenario": "happy"})
    oid2 = _oid_from_redirect(r2)
    assert oid1 == oid2  # 固定示例单号冲突时打开同一张
    with app.app_context():
        rows = dbmod.list_orders(dbmod.get_db())
        assert len(rows) == 1


# ---------------------------------------------------------------------------
# 表单录入解析与校验
# ---------------------------------------------------------------------------

def test_form_create_matrix_and_compute(client):
    form = {
        "code": "WO-FORM-1",
        "title": "表单录入",
        "spoke_code_0": "L", "spoke_min_0": "80", "spoke_max_0": "120", "spoke_init_0": "100",
        "spoke_code_1": "R", "spoke_min_1": "80", "spoke_max_1": "120", "spoke_init_1": "100",
        "step_name_1": "调一圈",
        "eff_1_0_lo": "-5", "eff_1_0_hi": "5",
        "eff_1_1_lo": "-3", "eff_1_1_hi": "3",
        "step_name_2": "调二圈",
        "eff_2_0_lo": "-20", "eff_2_0_hi": "0",  # 前缀2 下端 75 < 80 -> K=1
        "eff_2_1_lo": "-2", "eff_2_1_hi": "2",
    }
    r = client.post("/orders", data=form)
    assert r.status_code == 303, r.get_data(as_text=True)
    oid = _oid_from_redirect(r)
    plan = client.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan["max_k"] == 1


def test_form_validation_bad_range_returns_400_with_errors(client):
    form = {
        "code": "WO-BAD",
        "spoke_code_0": "L", "spoke_min_0": "100", "spoke_max_0": "90",  # 下限>=上限
        "spoke_init_0": "95",
        "step_name_1": "s1",
        "eff_1_0_lo": "5", "eff_1_0_hi": "-1",  # lo > hi
    }
    r = client.post("/orders", data=form)
    assert r.status_code == 400
    text = r.get_data(as_text=True)
    assert "下限必须小于上限" in text and "范围应为" in text


def test_json_validation_errors(client):
    r = client.post("/orders", json={"code": "X", "spokes": [], "steps": []})
    assert r.status_code == 400
    assert "errors" in r.get_json()


def test_duplicate_code_conflict(client):
    client.post("/orders", json=HAPPY_JSON)
    r = client.post("/orders", json=HAPPY_JSON)
    assert r.status_code == 409


# ---------------------------------------------------------------------------
# SQLite 持久化：换一个 app 实例（模拟重启）数据仍在
# ---------------------------------------------------------------------------

def test_persistence_across_restart(tmp_path):
    db_path = str(tmp_path / "persist.db")
    app1 = create_app({"DATABASE": db_path, "TESTING": True})
    c1 = app1.test_client()
    oid = c1.post("/orders", json=HAPPY_JSON).get_json()["id"]
    c1.post(f"/orders/{oid}/permits", data={"claim": "4"})

    app2 = create_app({"DATABASE": db_path, "TESTING": True})
    c2 = app2.test_client()
    page = c2.get(f"/orders/{oid}")
    assert page.status_code == 200 and "WO-TEST-HAPPY" in page.get_data(as_text=True)
    plan = c2.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan["max_k"] == 4

    with app2.app_context():
        db = dbmod.get_db()
        permit = dbmod.get_open_permit(db, oid)
        assert permit is not None and permit["claim"] == 4
        pid = permit["id"]
    c2.post(
        f"/permits/{pid}/report",
        data={"done": "4", **_readings(range(1, 7), FINAL_READINGS)},
    )

    app3 = create_app({"DATABASE": db_path, "TESTING": True})
    c3 = app3.test_client()
    plan3 = c3.get(f"/api/orders/{oid}/plan").get_json()["plan"]
    assert plan3["state"] == "done" and plan3["progress"] == 4


def test_report_permit_double_submit_guard(app, client):
    oid = client.post("/orders", json=HAPPY_JSON).get_json()["id"]
    client.post(f"/orders/{oid}/permits", data={"claim": "1"})
    with app.app_context():
        db = dbmod.get_db()
        pid = dbmod.get_open_permit(db, oid)["id"]
        readings = {i: 110.0 for i in range(1, 7)}
        dbmod.report_permit(db, permit_id=pid, done=1, readings=readings)
        with pytest.raises(dbmod.PermitAlreadyReported):
            dbmod.report_permit(db, permit_id=pid, done=1, readings=readings)
        # 第二次未产生任何进度/读数追加
        assert dbmod.get_order(db, oid)["progress"] == 1
        assert db.execute(
            "SELECT COUNT(*) AS c FROM measurements WHERE source='report'"
        ).fetchone()["c"] == 6
