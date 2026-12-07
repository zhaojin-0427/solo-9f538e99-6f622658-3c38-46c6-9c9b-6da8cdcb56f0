"""校圈放行的核心计算逻辑（不依赖 Flask / SQLite，便于单元测试）。

业务规则
--------
* 一个工单包含固定顺序的最多 12 个步骤；每个步骤对每根辐条给出一个张力
  变化区间 ``[d_low, d_high]``（d_low <= d_high，可为负，表示减量）。
* 每根辐条有张力限值 ``[t_min, t_max]`` 和当前实测读数（初始为初测值，
  回报后为最新实测值）。
* 从当前进度 ``progress``（已完成步数）出发，对后续步骤做“逐前缀最坏包络”
  累加：对前缀 k，第 s 根辐条的可能张力区间为
      [T_s + Σ d_low_i, T_s + Σ d_high_i]
  （i 取接下来的第 1..k 步）。
  只要某个前缀的任一端点超出 ``[t_min, t_max]``，该前缀就不可放行；
  因此最多可连做步数 = 第一个不安全前缀之前的步数。

这种双侧包络检查保证：无论每一步的实际增减落在给定区间内的何处，
每个中间时刻的张力都不会越限。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

# 浮点比较容差（十进制输入求和后的误差远小于此）
EPS = 1e-9


@dataclass
class Breach:
    """一处可能越限的诊断信息。"""

    spoke_id: int
    code: str
    kind: str  # 'below_min' | 'above_max'
    limit: float
    projected: float
    delta: float
    prefix_k: int | None  # 第几个连做前缀；0 表示当前读数本身已越限
    seq: int | None
    step_name: str | None
    at_baseline: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "spoke_id": self.spoke_id,
            "code": self.code,
            "kind": self.kind,
            "kind_label": "低于下限" if self.kind == "below_min" else "高于上限",
            "limit": self.limit,
            "projected": self.projected,
            "delta": self.delta,
            "prefix_k": self.prefix_k,
            "seq": self.seq,
            "step_name": self.step_name,
            "at_baseline": self.at_baseline,
        }


def _is_below(value: float, lower: float) -> bool:
    return value < lower - EPS


def _is_above(value: float, upper: float) -> bool:
    return value > upper + EPS


def build_plan(
    *,
    progress: int,
    spokes: Sequence[Mapping[str, Any]],
    steps: Sequence[Mapping[str, Any]],
    effects: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """计算从 ``progress`` 之后开始的连做推演。

    参数
    ----
    progress:
        已完成的步骤数（0 表示尚未开始；steps 按 seq 升序、seq 从 1 连续）。
    spokes:
        每项含 ``id, code, t_min, t_max, reading``（reading 为当前最新实测）。
    steps:
        全部固定顺序步骤，每项含 ``seq, name``。
    effects:
        每项含 ``step_seq, spoke_id, d_low, d_high``；缺失的组合按 (0, 0) 处理。
    """
    spokes = list(spokes)
    steps = sorted(steps, key=lambda s: int(s["seq"]))
    total = len(steps)
    progress = max(0, min(int(progress), total))
    remaining_steps = steps[progress:]
    remaining = len(remaining_steps)

    limits: dict[int, tuple[float, float]] = {}
    codes: dict[int, str] = {}
    readings: dict[int, float] = {}
    for sp in spokes:
        sid = int(sp["id"])
        limits[sid] = (float(sp["t_min"]), float(sp["t_max"]))
        codes[sid] = str(sp.get("code") or f"#{sid}")
        readings[sid] = float(sp["reading"])

    # (step_seq, spoke_id) -> (d_low, d_high)
    effect_map: dict[tuple[int, int], tuple[float, float]] = {}
    for ef in effects:
        effect_map[(int(ef["step_seq"]), int(ef["spoke_id"]))] = (
            float(ef["d_low"]),
            float(ef["d_high"]),
        )

    def delta(seq: int, sid: int) -> tuple[float, float]:
        return effect_map.get((seq, sid), (0.0, 0.0))

    # 1) 当前读数（前缀 0）本身是否已越限
    baseline_breaches: list[Breach] = []
    for sid, (lo_lim, hi_lim) in limits.items():
        t0 = readings[sid]
        if _is_below(t0, lo_lim):
            baseline_breaches.append(
                Breach(sid, codes[sid], "below_min", lo_lim, t0, 0.0, 0, None, None, True)
            )
        elif _is_above(t0, hi_lim):
            baseline_breaches.append(
                Breach(sid, codes[sid], "above_max", hi_lim, t0, 0.0, 0, None, None, True)
            )

    # 2) 逐前缀累加最不利端点
    cum_low = {sid: readings[sid] for sid in limits}
    cum_high = {sid: readings[sid] for sid in limits}
    prefixes: list[dict[str, Any]] = []
    # 每个 (辐条, 越限方向) 第一次出现的诊断，用于“可能越限的辐条”清单
    first_risk: dict[tuple[int, str], Breach] = {}
    first_bad_k: int | None = None

    for k, step in enumerate(remaining_steps, start=1):
        seq = int(step["seq"])
        name = str(step.get("name") or f"第{seq}步")
        spoke_rows: list[dict[str, Any]] = []
        prefix_safe = True

        for sid in limits:
            d_lo, d_hi = delta(seq, sid)
            cum_low[sid] += d_lo
            cum_high[sid] += d_hi
            lo_lim, hi_lim = limits[sid]
            lo_end = cum_low[sid]
            hi_end = cum_high[sid]
            lo_ok = not _is_below(lo_end, lo_lim)
            hi_ok = not _is_above(hi_end, hi_lim)
            if not (lo_ok and hi_ok):
                prefix_safe = False

            row = {
                "spoke_id": sid,
                "code": codes[sid],
                "t_min": lo_lim,
                "t_max": hi_lim,
                "reading": readings[sid],
                "d_low": d_lo,
                "d_high": d_hi,
                "lo_end": lo_end,
                "hi_end": hi_end,
                "lo_ok": lo_ok,
                "hi_ok": hi_ok,
                "lo_margin": lo_end - lo_lim,
                "hi_margin": hi_lim - hi_end,
            }
            spoke_rows.append(row)

            if not lo_ok and (sid, "below_min") not in first_risk:
                first_risk[(sid, "below_min")] = Breach(
                    sid, codes[sid], "below_min", lo_lim, lo_end,
                    lo_end - readings[sid], k, seq, name,
                )
            if not hi_ok and (sid, "above_max") not in first_risk:
                first_risk[(sid, "above_max")] = Breach(
                    sid, codes[sid], "above_max", hi_lim, hi_end,
                    hi_end - readings[sid], k, seq, name,
                )

        prefixes.append(
            {
                "k": k,
                "seq": seq,
                "name": name,
                "safe": prefix_safe,
                "spokes": spoke_rows,
            }
        )
        if not prefix_safe and first_bad_k is None:
            first_bad_k = k

    # 当前读数本身已越限：任何后续放行都无从保证，直接判定 K=0
    if remaining == 0:
        max_k = 0
        blockers: list[Breach] = []
    elif baseline_breaches:
        max_k = 0
        blockers = baseline_breaches
    elif first_bad_k is None:
        max_k = remaining
        blockers = []
    else:
        max_k = first_bad_k - 1
        bad_prefix = prefixes[first_bad_k - 1]
        blockers = []
        for row in bad_prefix["spokes"]:
            if not row["lo_ok"]:
                blockers.append(Breach(
                    row["spoke_id"], row["code"], "below_min", row["t_min"],
                    row["lo_end"], row["lo_end"] - row["reading"],
                    bad_prefix["k"], bad_prefix["seq"], bad_prefix["name"],
                ))
            if not row["hi_ok"]:
                blockers.append(Breach(
                    row["spoke_id"], row["code"], "above_max", row["t_max"],
                    row["hi_end"], row["hi_end"] - row["reading"],
                    bad_prefix["k"], bad_prefix["seq"], bad_prefix["name"],
                ))

    risks = list(baseline_breaches) + list(first_risk.values())

    return {
        "progress": progress,
        "total": total,
        "remaining": remaining,
        "max_k": max_k,
        "first_bad_k": first_bad_k,
        "baseline_blocked": bool(baseline_breaches) and remaining > 0,
        "state": "done" if remaining == 0 else ("releasable" if max_k >= 1 else "blocked"),
        "baseline_breaches": [b.to_dict() for b in baseline_breaches],
        "blockers": [b.to_dict() for b in blockers],
        "risks": [b.to_dict() for b in risks],
        "prefixes": prefixes,
    }


def validate_claim(plan: Mapping[str, Any], claim: int) -> int:
    """把领单步数限制在 1..max_k；非法时抛出 ValueError。"""
    max_k = int(plan["max_k"])
    if not isinstance(claim, int) or isinstance(claim, bool):
        raise ValueError("领单步数必须是整数")
    if claim < 1:
        raise ValueError("至少领取 1 步")
    if claim > max_k:
        raise ValueError(f"最多只能连做 {max_k} 步，不能领取 {claim} 步")
    return claim


def format_num(value: float, digits: int = 3) -> str:
    """紧凑数字格式化：去掉浮点尾差与多余的 0。"""
    if value is None:
        return ""
    text = f"{float(value):.{digits}f}".rstrip("0").rstrip(".")
    return text or "0"
