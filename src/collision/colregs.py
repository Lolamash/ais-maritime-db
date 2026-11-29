"""国际海上避碰规则（COLREGs）会遇局面判别、船型解码与避让处置建议。"""

from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_M = 6_371_008.8
KNOT_TO_MPS = 0.514444


@dataclass(frozen=True)
class AvoidanceAdvice:
    """单对近距会遇船只的避碰研判结果。"""

    encounter_type: str        # 对遇局面 / 交叉相遇 / 追越局面 / 伴航或编队作业 / 港区近距会遇
    rule_ref: str              # COLREGs 条款说明
    give_way_vessel: str       # 让路船提示
    action_advice: str         # 具体调度避让建议
    is_escort_likely: bool     # 是否疑似拖轮伴航/引航作业
    priority_tag: str          # 重点危化/客船标记（空字符串表示普通船）


def decode_vessel_type(code: object) -> tuple[str, bool]:
    """将标准 AIS 船型编码解码为中文类别，并返回是否为重点高危船型（油轮/客船）。"""
    if code is None or (isinstance(code, float) and math.isnan(code)):
        return "普通船舶", False
    try:
        v = int(code)
    except (TypeError, ValueError):
        return "普通船舶", False

    if 80 <= v <= 89:
        return "油轮/危化品船", True
    if 60 <= v <= 69:
        return "客船/渡轮", True
    if 70 <= v <= 79:
        return "货船", False
    if v in (31, 32, 52):
        return "拖轮", False
    if v == 50:
        return "引航船", False
    if v in (33, 34, 35):
        return "工程/作业船", False
    if v == 30:
        return "渔船", False
    if 40 <= v <= 49:
        return "高速船", False
    if v in (51, 53, 55):
        return "公务/救助船", False
    if v in (36, 37):
        return "帆船/游艇", False
    return f"其他船型({v})", False


def _is_support_vessel(code: object) -> bool:
    try:
        return int(code) in (31, 32, 50, 52)
    except (TypeError, ValueError):
        return False


def _initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    lat1_r, lon1_r = math.radians(lat1), math.radians(lon1)
    lat2_r, lon2_r = math.radians(lat2), math.radians(lon2)
    dlon = lon2_r - lon1_r
    y = math.sin(dlon) * math.cos(lat2_r)
    x = math.cos(lat1_r) * math.sin(lat2_r) - math.sin(lat1_r) * math.cos(lat2_r) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _angle_diff_deg(a: float, b: float) -> float:
    diff = abs(a - b) % 360.0
    return min(diff, 360.0 - diff)


def _valid_angle(val: object) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or f < 0.0 or f >= 360.0:
        return None
    return f


def _valid_float(val: object) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def compute_dcpa_tcpa(
    lat1: float,
    lon1: float,
    sog1: float | None,
    cog1: float | None,
    lat2: float,
    lon2: float,
    sog2: float | None,
    cog2: float | None,
) -> tuple[float | None, float | None]:
    """根据当前船位与航速航向矢量推算 DCPA（米）与 TCPA（分钟）。"""
    c1, c2 = _valid_angle(cog1), _valid_angle(cog2)
    v1_kn, v2_kn = _valid_float(sog1), _valid_float(sog2)
    if c1 is None or c2 is None or v1_kn is None or v2_kn is None:
        return None, None

    mid_lat_r = math.radians((lat1 + lat2) / 2.0)
    dx = math.radians(lon2 - lon1) * EARTH_RADIUS_M * math.cos(mid_lat_r)
    dy = math.radians(lat2 - lat1) * EARTH_RADIUS_M

    vx1 = v1_kn * KNOT_TO_MPS * math.sin(math.radians(c1))
    vy1 = v1_kn * KNOT_TO_MPS * math.cos(math.radians(c1))
    vx2 = v2_kn * KNOT_TO_MPS * math.sin(math.radians(c2))
    vy2 = v2_kn * KNOT_TO_MPS * math.cos(math.radians(c2))

    rvx = vx2 - vx1
    rvy = vy2 - vy1
    rv2 = rvx * rvx + rvy * rvy
    if rv2 < 1e-4:
        return round(math.hypot(dx, dy), 1), 0.0

    tcpa_sec = -(dx * rvx + dy * rvy) / rv2
    if tcpa_sec <= 0:
        return round(math.hypot(dx, dy), 1), round(tcpa_sec / 60.0, 1)

    cpa_x = dx + rvx * tcpa_sec
    cpa_y = dy + rvy * tcpa_sec
    return round(math.hypot(cpa_x, cpa_y), 1), round(tcpa_sec / 60.0, 1)


def evaluate_encounter_advice(
    *,
    vessel_name_1: str,
    vessel_name_2: str,
    lat_1: float,
    lon_1: float,
    sog_1: object,
    cog_1: object,
    lat_2: float,
    lon_2: float,
    sog_2: object,
    cog_2: object,
    vessel_type_1: object = None,
    vessel_type_2: object = None,
    length_1: object = None,
    length_2: object = None,
    encounter_points: int = 1,
) -> AvoidanceAdvice:
    """基于 COLREGs 第 13/14/15 条判别会遇局面并生成海事调度避让建议。"""
    type_1, prio_1 = decode_vessel_type(vessel_type_1)
    type_2, prio_2 = decode_vessel_type(vessel_type_2)
    len_1, len_2 = _valid_float(length_1), _valid_float(length_2)

    priority_notes: list[str] = []
    if prio_1:
        priority_notes.append(f"{vessel_name_1}({type_1})")
    if prio_2:
        priority_notes.append(f"{vessel_name_2}({type_2})")
    if not priority_notes:
        if len_1 and len_1 >= 150:
            priority_notes.append(f"{vessel_name_1}(大型船 {len_1:.0f}m)")
        if len_2 and len_2 >= 150:
            priority_notes.append(f"{vessel_name_2}(大型船 {len_2:.0f}m)")
    priority_tag = "重点关注：" + "、".join(priority_notes) if priority_notes else ""

    c1 = _valid_angle(cog_1)
    c2 = _valid_angle(cog_2)
    v1 = _valid_float(sog_1) or 0.0
    v2 = _valid_float(sog_2) or 0.0

    # 航向缺失或双船均极低速时，按港内/狭水道低速近距会遇处置
    if c1 is None or c2 is None or (v1 < 1.2 and v2 < 1.2):
        return AvoidanceAdvice(
            encounter_type="港区低速近距会遇",
            rule_ref="COLREGs 第 6 条（安全航速）",
            give_way_vessel="双方协同减速",
            action_advice=(
                f"{vessel_name_1} 与 {vessel_name_2} 当前航速较低或处于港区作业水域，"
                "建议立即保持安全航速、加强瞭望并通过 VHF 16 频道确认双方操纵意图。"
            ),
            is_escort_likely=False,
            priority_tag=priority_tag,
        )

    hdg_diff = _angle_diff_deg(c1, c2)
    speed_diff = abs(v1 - v2)
    brg_1_to_2 = _initial_bearing_deg(lat_1, lon_1, lat_2, lon_2)
    brg_2_to_1 = (brg_1_to_2 + 180.0) % 360.0
    rel_2_from_1 = (brg_1_to_2 - c1 + 360.0) % 360.0  # 0~180 右舷, 180~360 左舷
    rel_1_from_2 = (brg_2_to_1 - c2 + 360.0) % 360.0

    # 1. 疑似拖轮伴航 / 稳定并航编队
    if hdg_diff <= 20.0 and speed_diff <= 1.5 and (
        _is_support_vessel(vessel_type_1) or _is_support_vessel(vessel_type_2) or encounter_points >= 8
    ):
        return AvoidanceAdvice(
            encounter_type="伴航 / 编队并航",
            rule_ref="港区作业识别（降级提示）",
            give_way_vessel="核实编队状态",
            action_advice=(
                f"{vessel_name_1} 与 {vessel_name_2} 航向一致（夹角 {hdg_diff:.0f}°）且航速接近，"
                "疑似拖轮伴航、引航或同向编队并航；建议调度员核实作业报备，保持横向安全余量。"
            ),
            is_escort_likely=True,
            priority_tag=priority_tag,
        )

    # 2. 对遇局面（COLREGs 第 14 条）：航向近乎相反
    if hdg_diff >= 155.0:
        return AvoidanceAdvice(
            encounter_type="对遇局面",
            rule_ref="COLREGs 第 14 条（对遇局面）",
            give_way_vessel="双船均为让路船",
            action_advice=(
                f"{vessel_name_1}（航向 {c1:.0f}°）与 {vessel_name_2}（航向 {c2:.0f}°）呈迎面对遇态势，"
                "建议双船各自及早向右大幅转向，互从左舷安全驶过并避免临近时左转。"
            ),
            is_escort_likely=False,
            priority_tag=priority_tag,
        )

    # 3. 追越局面（COLREGs 第 13 条）：同向行驶且存在速度差
    if hdg_diff <= 35.0:
        # 位于前方的船相对方位在追越船船首附近（< 90° 或 > 270°）
        v1_behind = rel_2_from_1 <= 90.0 or rel_2_from_1 >= 270.0
        if v1 > v2 or (speed_diff < 0.5 and v1_behind):
            overtaking, overtaken = vessel_name_1, vessel_name_2
        else:
            overtaking, overtaken = vessel_name_2, vessel_name_1
        return AvoidanceAdvice(
            encounter_type="追越局面",
            rule_ref="COLREGs 第 13 条（追越）",
            give_way_vessel=f"{overtaking}（追越船让路）",
            action_advice=(
                f"{overtaking} 正在同向逼近 {overtaken}，依据追越规则 {overtaking} 须主动让清 "
                f"{overtaken} 航道并拉开横向安全距离；{overtaken} 保持原航向航速并注意船吸效应。"
            ),
            is_escort_likely=False,
            priority_tag=priority_tag,
        )

    # 4. 交叉相遇（COLREGs 第 15 条）：有他船在本船右舷者为让路船
    if 0.0 < rel_2_from_1 < 180.0 and not (0.0 < rel_1_from_2 < 180.0):
        give_way, stand_on = vessel_name_1, vessel_name_2
    elif 0.0 < rel_1_from_2 < 180.0 and not (0.0 < rel_2_from_1 < 180.0):
        give_way, stand_on = vessel_name_2, vessel_name_1
    elif rel_2_from_1 <= rel_1_from_2:
        give_way, stand_on = vessel_name_1, vessel_name_2
    else:
        give_way, stand_on = vessel_name_2, vessel_name_1

    return AvoidanceAdvice(
        encounter_type="交叉相遇",
        rule_ref="COLREGs 第 15 条（交叉相遇局面）",
        give_way_vessel=f"{give_way}（让路船）",
        action_advice=(
            f"两船航向交叉（夹角 {hdg_diff:.0f}°），{stand_on} 位于 {give_way} 右舷侧；"
            f"建议 {give_way} 立即向右大幅转向或减速从 {stand_on} 船尾安全通过，切忌强行横越船首；"
            f"{stand_on} 保持航向航速并随时准备采取最有助于避碰的协助行动。"
        ),
        is_escort_likely=False,
        priority_tag=priority_tag,
    )
