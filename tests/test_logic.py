"""核心推演逻辑的单元测试。"""

from wheel_release.logic import build_plan, validate_claim
from wheel_release.sample import HAPPY, RISK


def _plan_from_sample(data, progress=0, readings=None):
    spokes = []
    for i, sp in enumerate(data["spokes"], start=1):
        spokes.append({
            "id": i,
            "code": sp["code"],
            "t_min": sp["t_min"],
            "t_max": sp["t_max"],
            "reading": (readings or {}).get(i, sp["initial"]),
        })
    steps = [{"seq": s["seq"], "name": s["name"]} for s in data["steps"]]
    effects = []
    for s in data["steps"]:
        for i, pair in enumerate(s["ranges"], start=1):
            effects.append({
                "step_seq": s["seq"], "spoke_id": i,
                "d_low": pair[0], "d_high": pair[1],
            })
    return build_plan(progress=progress, spokes=spokes, steps=steps, effects=effects)


def test_happy_sample_all_four_steps_safe():
    plan = _plan_from_sample(HAPPY)
    assert plan["state"] == "releasable"
    assert plan["remaining"] == 4
    assert plan["max_k"] == 4
    assert plan["first_bad_k"] is None
    assert all(p["safe"] for p in plan["prefixes"])
    # 每根辐条第 4 前缀的端点都在限值内
    last = plan["prefixes"][-1]
    for row in last["spokes"]:
        assert row["lo_ok"] and row["hi_ok"], row
        assert row["lo_end"] >= row["t_min"]
        assert row["hi_end"] <= row["t_max"]


def test_risk_sample_blocks_at_first_prefix_with_two_spokes():
    plan = _plan_from_sample(RISK)
    assert plan["state"] == "blocked"
    assert plan["max_k"] == 0
    assert plan["first_bad_k"] == 1
    codes = {b["code"]: b for b in plan["blockers"]}
    assert "A1" in codes and codes["A1"]["kind"] == "below_min"
    assert codes["A1"]["projected"] == 97  # 103 + (-6)
    assert "A2" in codes and codes["A2"]["kind"] == "above_max"
    assert codes["A2"]["projected"] == 142  # 137 + 5
    # A3/A4 首前缀安全，不应出现在 blockers
    assert "A3" not in codes and "A4" not in codes


def test_first_unsafe_prefix_caps_chain_even_if_later_recovers():
    spokes = [{"id": 1, "code": "X", "t_min": 0, "t_max": 100, "reading": 50}]
    steps = [{"seq": 1, "name": "s1"}, {"seq": 2, "name": "s2"}, {"seq": 3, "name": "s3"}]
    effects = [
        {"step_seq": 1, "spoke_id": 1, "d_low": 0, "d_high": 0},
        {"step_seq": 2, "spoke_id": 1, "d_low": -60, "d_high": 0},  # 下端 -10 越限
        {"step_seq": 3, "spoke_id": 1, "d_low": 20, "d_high": 20},   # 之后会“恢复”
    ]
    plan = build_plan(progress=0, spokes=spokes, steps=steps, effects=effects)
    assert plan["max_k"] == 1
    assert plan["first_bad_k"] == 2
    assert not plan["prefixes"][1]["safe"]
    assert plan["prefixes"][2]["safe"]  # 第 3 前缀包络回到限内，但连做仍被第 2 步截断


def test_both_endpoints_checked_at_single_prefix():
    spokes = [{"id": 1, "code": "X", "t_min": 40, "t_max": 60, "reading": 50}]
    steps = [{"seq": 1, "name": "big"}]
    effects = [{"step_seq": 1, "spoke_id": 1, "d_low": -20, "d_high": 20}]
    plan = build_plan(progress=0, spokes=spokes, steps=steps, effects=effects)
    assert plan["max_k"] == 0
    kinds = {b["kind"] for b in plan["blockers"]}
    assert kinds == {"below_min", "above_max"}


def test_baseline_already_out_of_limits_blocks_release():
    spokes = [{"id": 1, "code": "X", "t_min": 40, "t_max": 60, "reading": 39}]
    steps = [{"seq": 1, "name": "s1"}]
    effects = [{"step_seq": 1, "spoke_id": 1, "d_low": 0, "d_high": 0}]
    plan = build_plan(progress=0, spokes=spokes, steps=steps, effects=effects)
    assert plan["state"] == "blocked"
    assert plan["max_k"] == 0
    assert plan["baseline_blocked"] is True
    assert plan["blockers"][0]["at_baseline"] is True


def test_progress_skips_completed_steps_and_uses_new_readings():
    # 已完成 2 步、实测值改变后，只推演剩余 2 步
    readings = {1: 112, 2: 107, 3: 108, 4: 115, 5: 104, 6: 105}
    plan = _plan_from_sample(HAPPY, progress=2, readings=readings)
    assert plan["progress"] == 2
    assert plan["remaining"] == 2
    assert plan["max_k"] == 2
    assert [p["seq"] for p in plan["prefixes"]] == [3, 4]


def test_validate_claim_bounds():
    plan = {"max_k": 3}
    assert validate_claim(plan, 1) == 1
    assert validate_claim(plan, 3) == 3
    for bad in (0, 4, -1):
        try:
            validate_claim(plan, bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"claim {bad} should be rejected")
