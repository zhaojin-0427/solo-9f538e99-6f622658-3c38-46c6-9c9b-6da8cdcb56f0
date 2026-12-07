"""Flask 路由：工单录入、放行页、开单、凭单回报、示例与 JSON 接口。"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import Any

from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import db as dbmod
from .logic import EPS, build_plan, validate_claim
from .sample import HAPPY_FORM_JSON, SAMPLES

bp = Blueprint("wheel", __name__)

MAX_STEPS = 12
MAX_SPOKES = 24

_SPOKE_KEY_RE = re.compile(r"^spoke_(code|min|max|init)_(\d+)$")
_EFF_KEY_RE = re.compile(r"^eff_(\d+)_(\d+)_(lo|hi)$")
_STEP_NAME_RE = re.compile(r"^step_name_(\d+)$")


def _is_sqlite_busy(exc: sqlite3.Error) -> bool:
    """识别 SQLITE_BUSY(5)/SQLITE_LOCKED(6)：写锁占用或表锁。"""
    code = getattr(exc, "sqlite_errorcode", None)
    name = getattr(exc, "sqlite_errorname", "") or ""
    if code in (5, 6) or name in ("SQLITE_BUSY", "SQLITE_LOCKED"):
        return True
    text = str(exc).lower()
    return "database is locked" in text or "database table is locked" in text


# ---------------------------------------------------------------------------
# 视图装配
# ---------------------------------------------------------------------------

def _bundle(db: sqlite3.Connection, order_id: int) -> dict[str, Any] | None:
    order = dbmod.get_order(db, order_id)
    if order is None:
        return None
    spoke_rows = dbmod.get_spokes(db, order_id)
    latest = dbmod.latest_readings(db, order_id)
    spokes: list[dict[str, Any]] = []
    for row in spoke_rows:
        sp = dict(row)
        sp["reading"] = latest.get(int(row["id"]), float(row["initial_reading"]))
        sp["rstate"] = reading_state(sp["reading"], sp["t_min"], sp["t_max"])
        spokes.append(sp)
    steps = [dict(r) for r in dbmod.get_steps(db, order_id)]
    effects = [dict(r) for r in dbmod.get_effects(db, order_id)]
    plan = build_plan(
        progress=int(order["progress"]),
        spokes=spokes,
        steps=steps,
        effects=effects,
    )
    return {"order": dict(order), "spokes": spokes, "steps": steps,
            "effects": effects, "plan": plan}


def reading_state(value: float, low: float, high: float) -> str:
    """当前读数相对限值的状态：below / above / near / ok。"""
    if value < low - EPS:
        return "below"
    if value > high + EPS:
        return "above"
    span = high - low
    if span > 0 and (value - low < 0.08 * span or high - value < 0.08 * span):
        return "near"
    return "ok"


# ---------------------------------------------------------------------------
# 录入解析与校验
# ---------------------------------------------------------------------------

def _parse_float(raw: Any, label: str, errors: list[str], *, default: float | None = None) -> float | None:
    text = "" if raw is None else str(raw).strip()
    if text == "":
        if default is not None:
            return default
        errors.append(f"{label} 不能为空")
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        errors.append(f"{label} 不是有效数字：“{text}”")
        return None
    if not math.isfinite(value):
        errors.append(f"{label} 必须是有限数值")
        return None
    return value


def parse_order_form(form: Any) -> tuple[dict[str, Any], list[str]]:
    """解析矩阵表单。字段约定见 README。"""
    errors: list[str] = []
    code = (form.get("code") or "").strip()
    title = (form.get("title") or "").strip()
    if not code:
        errors.append("请填写工单号（唯一编号）。")

    spoke_idx = sorted({
        int(m.group(2))
        for key in form.keys()
        if (m := _SPOKE_KEY_RE.match(key)) is not None
    })
    if not spoke_idx:
        errors.append("至少需要录入 1 根辐条。")
    if len(spoke_idx) > MAX_SPOKES:
        errors.append(f"辐条数量最多 {MAX_SPOKES} 根。")
    if spoke_idx and spoke_idx != list(range(len(spoke_idx))):
        errors.append("辐条列编号必须从 0 连续排列。")
    idx_to_pos = {idx: pos for pos, idx in enumerate(spoke_idx)}

    spokes: list[dict[str, Any]] = []
    for pos, idx in enumerate(spoke_idx):
        default_code = f"S{pos + 1}"
        sp_code = (form.get(f"spoke_code_{idx}") or "").strip() or default_code
        t_min = _parse_float(form.get(f"spoke_min_{idx}"), f"辐条 {sp_code} 的张力下限", errors)
        t_max = _parse_float(form.get(f"spoke_max_{idx}"), f"辐条 {sp_code} 的张力上限", errors)
        initial = _parse_float(form.get(f"spoke_init_{idx}"), f"辐条 {sp_code} 的初测读数", errors)
        if t_min is not None and t_max is not None and t_min >= t_max:
            errors.append(f"辐条 {sp_code} 的下限必须小于上限。")
        spokes.append({"code": sp_code, "t_min": t_min, "t_max": t_max, "initial": initial})

    step_seqs = {
        int(m.group(1))
        for key in form.keys()
        if (m := (_STEP_NAME_RE.match(key) or _EFF_KEY_RE.match(key))) is not None
    }
    step_seqs = {s for s in step_seqs if s >= 1}
    if not step_seqs:
        errors.append("至少需要录入 1 个步骤。")
    max_seq = max(step_seqs, default=0)
    if max_seq > MAX_STEPS:
        errors.append(f"固定顺序步骤最多 {MAX_STEPS} 步。")
    if step_seqs and step_seqs != set(range(1, max_seq + 1)):
        errors.append("步骤序号必须从 1 开始连续编号。")

    steps: list[dict[str, Any]] = []
    for seq in range(1, max_seq + 1):
        name = (form.get(f"step_name_{seq}") or "").strip() or f"第{seq}步"
        ranges: list[list[float | None]] = []
        for idx in spoke_idx:
            pos = idx_to_pos[idx]
            sp_code = spokes[pos]["code"] if pos < len(spokes) else f"S{pos + 1}"
            low = _parse_float(
                form.get(f"eff_{seq}_{idx}_lo"),
                f"第 {seq} 步对辐条 {sp_code} 的变化下限", errors, default=0.0,
            )
            high = _parse_float(
                form.get(f"eff_{seq}_{idx}_hi"),
                f"第 {seq} 步对辐条 {sp_code} 的变化上限", errors, default=0.0,
            )
            if low is not None and high is not None and low > high + EPS:
                errors.append(f"第 {seq} 步对辐条 {sp_code} 的增减范围应为 [下限 ≤ 上限]。")
            ranges.append([low, high])
        steps.append({"seq": seq, "name": name, "ranges": ranges})

    return {"code": code, "title": title or code, "spokes": spokes, "steps": steps}, errors


def normalize_order_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """规范化 JSON 录入：spokes/steps/ranges 矩阵。"""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return {}, ["请求体必须是 JSON 对象。"]
    code = str(payload.get("code") or "").strip()
    title = str(payload.get("title") or "").strip()
    if not code:
        errors.append("请填写工单号 code。")

    raw_spokes = payload.get("spokes")
    if not isinstance(raw_spokes, list) or not raw_spokes:
        errors.append("spokes 必须是非空数组。")
        raw_spokes = []
    if len(raw_spokes) > MAX_SPOKES:
        errors.append(f"辐条数量最多 {MAX_SPOKES} 根。")

    spokes: list[dict[str, Any]] = []
    for i, sp in enumerate(raw_spokes):
        if not isinstance(sp, dict):
            errors.append(f"第 {i + 1} 根辐条格式错误。")
            continue
        sp_code = str(sp.get("code") or f"S{i + 1}").strip()
        t_min = _parse_float(sp.get("t_min", sp.get("min")), f"辐条 {sp_code} 下限", errors)
        t_max = _parse_float(sp.get("t_max", sp.get("max")), f"辐条 {sp_code} 上限", errors)
        initial = _parse_float(
            sp.get("initial", sp.get("initial_reading")), f"辐条 {sp_code} 初测", errors
        )
        if t_min is not None and t_max is not None and t_min >= t_max:
            errors.append(f"辐条 {sp_code} 下限必须小于上限。")
        spokes.append({"code": sp_code, "t_min": t_min, "t_max": t_max, "initial": initial})

    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        errors.append("steps 必须是非空数组。")
        raw_steps = []
    if len(raw_steps) > MAX_STEPS:
        errors.append(f"步骤最多 {MAX_STEPS} 步。")

    steps: list[dict[str, Any]] = []
    for s, st in enumerate(raw_steps, start=1):
        if not isinstance(st, dict):
            errors.append(f"第 {s} 步格式错误。")
            continue
        try:
            seq = int(st.get("seq", s))
        except (TypeError, ValueError):
            seq = s
        if seq != s:
            errors.append("steps 必须按固定顺序从 1 连续排列（seq 可省略）。")
        name = str(st.get("name") or f"第{s}步").strip()
        raw_ranges = st.get("ranges")
        if not isinstance(raw_ranges, list) or len(raw_ranges) != len(spokes):
            errors.append(f"第 {s} 步的 ranges 必须与辐条数量对齐（每根一个 [low, high]）。")
            raw_ranges = []
        ranges: list[list[float | None]] = []
        for i, r in enumerate(raw_ranges):
            sp_code = spokes[i]["code"] if i < len(spokes) else f"S{i + 1}"
            if not isinstance(r, (list, tuple)) or len(r) < 2:
                errors.append(f"第 {s} 步对辐条 {sp_code} 的范围必须是 [low, high]。")
                ranges.append([None, None])
                continue
            low = _parse_float(r[0], f"第 {s} 步对辐条 {sp_code} 变化下限", errors)
            high = _parse_float(r[1], f"第 {s} 步对辐条 {sp_code} 变化上限", errors)
            if low is not None and high is not None and low > high + EPS:
                errors.append(f"第 {s} 步对辐条 {sp_code} 的范围下限不能大于上限。")
            ranges.append([low, high])
        steps.append({"seq": s, "name": name, "ranges": ranges})

    return {"code": code, "title": title or code, "spokes": spokes, "steps": steps}, errors


# ---------------------------------------------------------------------------
# 页面路由
# ---------------------------------------------------------------------------

@bp.route("/healthz")
def healthz() -> Any:
    return jsonify({"ok": True, "service": "wheel-release"})


@bp.route("/")
def index() -> Any:
    db = dbmod.get_db()
    cards = []
    for order in dbmod.list_orders(db):
        bundle = _bundle(db, int(order["id"]))
        open_permit = dbmod.get_open_permit(db, int(order["id"]))
        cards.append({
            "order": order,
            "plan": bundle["plan"],
            "open_permit": open_permit,
        })
    return render_template("index.html", cards=cards, samples=SAMPLES)


@bp.route("/orders/new", methods=["GET"])
def order_new() -> Any:
    spoke_count = max(1, min(request.args.get("spokes", default=6, type=int), MAX_SPOKES))
    step_count = max(1, min(request.args.get("steps", default=4, type=int), MAX_STEPS))
    return render_template(
        "order_form.html",
        form=None,
        errors=[],
        spoke_count=spoke_count,
        step_count=step_count,
        sample_json=HAPPY_FORM_JSON,
        max_steps=MAX_STEPS,
        max_spokes=MAX_SPOKES,
    )


@bp.route("/orders", methods=["POST"])
def order_create() -> Any:
    db = dbmod.get_db()

    if request.is_json:
        try:
            payload = request.get_json(force=True)
        except Exception:
            payload = None
        data, errors = normalize_order_payload(payload or {})
        if errors:
            return jsonify({"ok": False, "errors": errors}), 400
        try:
            oid = dbmod.create_order(db, data)
        except sqlite3.IntegrityError:
            return jsonify({"ok": False, "errors": [f"工单号 {data['code']} 已存在"]}), 409
        return jsonify({
            "ok": True,
            "id": oid,
            "url": url_for("wheel.order_detail", order_id=oid),
        }), 201

    data, errors = parse_order_form(request.form)
    if errors:
        return render_template(
            "order_form.html",
            form=data,
            errors=errors,
            spoke_count=len(data["spokes"]) or 1,
            step_count=len(data["steps"]) or 1,
            sample_json=HAPPY_FORM_JSON,
            max_steps=MAX_STEPS,
            max_spokes=MAX_SPOKES,
        ), 400

    try:
        oid = dbmod.create_order(db, data)
    except sqlite3.IntegrityError:
        errors.append(f"工单号「{data['code']}」已存在，请更换唯一工单号。")
        return render_template(
            "order_form.html",
            form=data,
            errors=errors,
            spoke_count=len(data["spokes"]) or 1,
            step_count=len(data["steps"]) or 1,
            sample_json=HAPPY_FORM_JSON,
            max_steps=MAX_STEPS,
            max_spokes=MAX_SPOKES,
        ), 400

    flash(f"工单「{data['code']}」已录入：系统已按最坏叠加算出可连做步数，请发放放行单。", "success")
    return redirect(url_for("wheel.order_detail", order_id=oid), code=303)


@bp.route("/orders/sample", methods=["POST"])
def order_sample() -> Any:
    scenario = (
        request.form.get("scenario")
        or request.args.get("scenario")
        or (request.get_json(silent=True) or {}).get("scenario")
        or "happy"
    )
    if scenario not in SAMPLES:
        scenario = "happy"
    data = SAMPLES[scenario]
    db = dbmod.get_db()
    existing = dbmod.get_order_by_code(db, data["code"])
    if existing is None:
        try:
            oid = dbmod.create_order(db, data)
            flash(f"已载入示例工单「{data['title']}」。", "success")
        except sqlite3.IntegrityError:
            existing = dbmod.get_order_by_code(db, data["code"])
            oid = int(existing["id"])
            flash("示例工单已存在，直接打开现有单据。", "info")
    else:
        oid = int(existing["id"])
        flash("示例工单已存在，直接打开现有单据。", "info")
    return redirect(url_for("wheel.order_detail", order_id=oid), code=303)


@bp.route("/orders/<int:order_id>")
def order_detail(order_id: int) -> Any:
    db = dbmod.get_db()
    bundle = _bundle(db, order_id)
    if bundle is None:
        abort(404)

    open_permit_row = dbmod.get_open_permit(db, order_id)
    open_permit = dict(open_permit_row) if open_permit_row is not None else None
    covered: list[dict[str, Any]] = []
    if open_permit is not None:
        start = int(open_permit["start_progress"])
        claim = int(open_permit["claim"])
        covered = bundle["steps"][start:start + claim]

    permit_views: list[dict[str, Any]] = []
    for row in dbmod.list_permits(db, order_id):
        view = dict(row)
        view["baseline"] = json_loads(row["baseline_json"])
        view["report"] = json_loads(row["report_json"])
        permit_views.append(view)

    measurements = dbmod.list_measurements(db, order_id, limit=100)

    return render_template(
        "order_detail.html",
        o=bundle["order"],
        spokes=bundle["spokes"],
        spoke_map={int(s["id"]): s for s in bundle["spokes"]},
        steps=bundle["steps"],
        plan=bundle["plan"],
        open_permit=open_permit,
        covered=covered,
        permits=permit_views,
        measurements=measurements,
    )


def json_loads(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


@bp.route("/orders/<int:order_id>/permits", methods=["POST"])
def permit_create(order_id: int) -> Any:
    db = dbmod.get_db()
    bundle = _bundle(db, order_id)
    if bundle is None:
        abort(404)

    if dbmod.get_open_permit(db, order_id) is not None:
        flash("该工单已有一张未回报的放行单；同一工单同时只保留一张，请先凭单回报。", "error")
        return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="permit-panel"), code=303)

    raw_claim = (request.form.get("claim") or "").strip()
    try:
        claim = int(raw_claim)
    except ValueError:
        flash("请选择本次要领的步数（1 到系统计算的最大连做步数）。", "error")
        return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="release-panel"), code=303)

    try:
        validate_claim(bundle["plan"], claim)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="release-panel"), code=303)

    baseline = {int(sp["id"]): float(sp["reading"]) for sp in bundle["spokes"]}
    try:
        pid = dbmod.create_permit(
            db,
            order_id=order_id,
            claim=claim,
            start_progress=int(bundle["order"]["progress"]),
            baseline=baseline,
        )
    except sqlite3.IntegrityError:
        flash("已有一张未回报放行单（数据库唯一约束兜底），请先回报后再开新单。", "error")
        return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="permit-panel"), code=303)
    except sqlite3.Error as exc:
        if _is_sqlite_busy(exc):
            db.rollback()
            flash(
                "放行单未受理：数据库正忙（写锁被占用），本次领取步数未入账，"
                "单据状态保持不变，请稍后主动重试。",
                "error",
            )
            return redirect(
                url_for("wheel.order_detail", order_id=order_id, _anchor="release-panel"),
                code=303,
            )
        raise

    permit = dbmod.get_permit(db, pid)
    flash(
        f"放行单 {permit['permit_no'] if permit else pid} 已发放："
        f"允许从第 {int(bundle['order']['progress']) + 1} 步起连做 {claim} 步；"
        "可少领几步提前复测，做完或复测后凭单回报。",
        "success",
    )
    return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="permit-panel"), code=303)


@bp.route("/permits/<int:permit_id>/report", methods=["POST"])
def permit_report(permit_id: int) -> Any:
    db = dbmod.get_db()
    permit = dbmod.get_permit(db, permit_id)
    if permit is None:
        abort(404)
    order_id = int(permit["order_id"])

    # 旧单重报：幂等忽略，绝不改读数与进度
    if permit["status"] == "reported":
        flash(
            f"本次回报未入账：放行单 {permit['permit_no']} 已回报过，"
            "旧单重报不改变读数与进度；本页已并列展示已入账回报与本页未采纳的录入供核对，"
            "请在下方对下一张放行单另填。",
            "warning",
        )
        return redirect(
            url_for("wheel.order_detail", order_id=order_id, _anchor=f"reconcile-{permit_id}"),
            code=303,
        )

    bundle = _bundle(db, order_id)
    if bundle is None:
        abort(404)

    raw_done = (request.form.get("done") or "").strip()
    try:
        done = int(raw_done)
    except ValueError:
        flash("本次回报未入账：请选择实际做到的步数（含 0 步复测）。", "error")
        return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="report-panel"), code=303)

    claim = int(permit["claim"])
    if not 0 <= done <= claim:
        flash(
            f"本次回报未入账：实际完成步数必须在 0～{claim} 之间（领了 {claim} 步）。",
            "error",
        )
        return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="report-panel"), code=303)

    readings: dict[int, float] = {}
    errors: list[str] = []
    for sp in bundle["spokes"]:
        sid = int(sp["id"])
        raw = (request.form.get(f"reading_{sid}") or "").strip()
        try:
            value = float(raw)
        except ValueError:
            errors.append(f"辐条 {sp['code']} 的实测张力不是有效数字")
            continue
        if not math.isfinite(value):
            errors.append(f"辐条 {sp['code']} 的实测张力必须是有限数值")
            continue
        readings[sid] = value

    if errors or len(readings) != len(bundle["spokes"]):
        flash(
            "本次回报未入账：" + ("；".join(errors) if errors else "请填写全部辐条的实测张力后再回报。")
            + " 已填步数、读数与备注均保留在本页，可直接补填后重提。",
            "error",
        )
        return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="report-panel"), code=303)

    note = (request.form.get("note") or "").strip()
    try:
        dbmod.report_permit(
            db, permit_id=permit_id, done=done, readings=readings, note=note
        )
    except dbmod.PermitAlreadyReported:
        flash(
            f"本次回报未入账：放行单 {permit['permit_no']} 已回报过（可能在另一端已报结原单），"
            "旧单重报不改变读数与进度；本页已并列展示已入账回报与本页未采纳的录入供核对，"
            "请在下方对下一张放行单另填。",
            "warning",
        )
        return redirect(
            url_for("wheel.order_detail", order_id=order_id, _anchor=f"reconcile-{permit_id}"),
            code=303,
        )
    except sqlite3.Error as exc:
        if _is_sqlite_busy(exc):
            db.rollback()
            flash(
                "本次回报未入账：数据库正忙（写锁被占用，已短等仍未取得锁），"
                "放行单仍为未回报、进度与读数均未改变；本页录入已保留，请稍后主动重提。",
                "error",
            )
            return redirect(
                url_for("wheel.order_detail", order_id=order_id, _anchor="report-panel"),
                code=303,
            )
        raise

    refreshed = _bundle(db, order_id)
    plan = refreshed["plan"]
    if plan["state"] == "done":
        msg = f"回报成功：{plan['total']} 个步骤已全部完成，未做部分已作废。"
        category = "success"
    elif plan["state"] == "blocked":
        msg = (
            f"回报成功：实测读数已保存，进度推进到第 {plan['progress']} 步；"
            "但剩余步骤按最不利累加已无法保证在限内（最多连做 0 步），"
            "请查看下方可能越限的辐条并先处理。"
        )
        category = "warning"
    else:
        msg = (
            f"回报成功：进度推进到第 {plan['progress']} 步，未做的 {claim - done} 步已作废；"
            f"从实测值重算，下一步起最多可连做 {plan['max_k']} 步。"
        )
        category = "success"
    flash(msg, category)
    return redirect(url_for("wheel.order_detail", order_id=order_id, _anchor="release-panel"), code=303)


@bp.route("/api/orders/<int:order_id>/plan")
def api_plan(order_id: int) -> Any:
    bundle = _bundle(dbmod.get_db(), order_id)
    if bundle is None:
        return jsonify({"ok": False, "error": "order not found"}), 404
    return jsonify({
        "ok": True,
        "order": bundle["order"],
        "spokes": bundle["spokes"],
        "plan": bundle["plan"],
    })
