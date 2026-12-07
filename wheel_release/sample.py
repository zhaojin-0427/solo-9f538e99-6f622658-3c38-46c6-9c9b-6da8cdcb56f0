"""一键演示用的示例工单数据（数值经过人工核对，覆盖正常与越限预警两类场景）。"""

from __future__ import annotations

HAPPY = {
    "code": "DEMO-HAPPY",
    "title": "示例·后轮校圈（6 辐条 4 步，全程可连做）",
    "spokes": [
        {"code": "S1 左法兰", "t_min": 90, "t_max": 125, "initial": 110},
        {"code": "S2 左飞轮", "t_min": 90, "t_max": 125, "initial": 108},
        {"code": "S3 右法兰", "t_min": 90, "t_max": 125, "initial": 104},
        {"code": "S4 右飞轮", "t_min": 95, "t_max": 130, "initial": 112},
        {"code": "S5 左上", "t_min": 90, "t_max": 125, "initial": 106},
        {"code": "S6 右下", "t_min": 90, "t_max": 125, "initial": 107},
    ],
    "steps": [
        {"seq": 1, "name": "粗调偏心（径向初调）", "ranges": [
            [-6, 2], [-4, 4], [-2, 6], [-5, 1], [-3, 3], [-4, 5]]},
        {"seq": 2, "name": "校正圆跳动", "ranges": [
            [-3, 5], [-5, 2], [-4, 4], [-2, 6], [-6, 2], [-3, 3]]},
        {"seq": 3, "name": "张力均衡", "ranges": [
            [-8, 4], [-6, 6], [-6, 3], [-5, 8], [-4, 7], [-7, 4]]},
        {"seq": 4, "name": "终检微调", "ranges": [
            [-2, 2], [-2, 2], [-1, 2], [-3, 1], [-2, 3], [-2, 2]]},
    ],
}

RISK = {
    "code": "DEMO-RISK",
    "title": "示例·越限预警（首步最坏情况即越限）",
    "spokes": [
        {"code": "A1", "t_min": 100, "t_max": 140, "initial": 103},
        {"code": "A2", "t_min": 100, "t_max": 140, "initial": 137},
        {"code": "A3", "t_min": 100, "t_max": 140, "initial": 120},
        {"code": "A4", "t_min": 100, "t_max": 140, "initial": 118},
    ],
    "steps": [
        {"seq": 1, "name": "上胎初调", "ranges": [
            [-6, 2], [-2, 5], [-2, 2], [-3, 3]]},
        {"seq": 2, "name": "偏摆校正", "ranges": [
            [-1, 1], [-1, 1], [-2, 2], [-1, 2]]},
        {"seq": 3, "name": "张力精调", "ranges": [
            [-1, 1], [-1, 1], [-1, 1], [-1, 1]]},
    ],
}

SAMPLES = {"happy": HAPPY, "risk": RISK}

# 供新建页 JS“填入示例”使用的精简矩阵（与 HAPPY 一致）
HAPPY_FORM_JSON = {
    "spoke_count": 6,
    "step_count": 4,
    "codes": [s["code"] for s in HAPPY["spokes"]],
    "mins": [s["t_min"] for s in HAPPY["spokes"]],
    "maxs": [s["t_max"] for s in HAPPY["spokes"]],
    "inits": [s["initial"] for s in HAPPY["spokes"]],
    "names": [st["name"] for st in HAPPY["steps"]],
    "ranges": [st["ranges"] for st in HAPPY["steps"]],
}
