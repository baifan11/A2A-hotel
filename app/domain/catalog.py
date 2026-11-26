"""Static hotel profile and exact 42-room catalog from PRD Appendix A."""

from __future__ import annotations

from typing import Any

from app.domain.contracts import MaxOccupancy, RoomSpec, RoomType

HOTEL_NAME = "云栖精品设计酒店"
HOTEL_PHONE = "0571-8890-2026"

ROOM_TYPE_NAMES: dict[RoomType, str] = {
    RoomType.KING: "雅致大床房",
    RoomType.TWIN: "商务双床房",
    RoomType.SUITE: "行政家庭套房",
}

BASE_TYPE_PRICE: dict[RoomType, int] = {
    RoomType.KING: 580,
    RoomType.TWIN: 620,
    RoomType.SUITE: 1180,
}

EXTRA_BED_PRICE_PER_NIGHT = 150


def compute_weekday_price(room_type: RoomType, floor: int, is_street_facing: bool) -> int:
    base = BASE_TYPE_PRICE[room_type]
    if floor in (2, 3):
        floor_add = 0
    elif floor in (4, 5):
        floor_add = 15
    else:
        floor_add = 20
    quiet_add = 0 if is_street_facing else 10
    return base + floor_add + quiet_add


def normalize_room_type(raw: str | None) -> RoomType | None:
    if raw is None:
        return None
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    king_aliases = {
        "king",
        "大床",
        "大床房",
        "雅致大床",
        "雅致大床房",
        "单床",
        "单人床",
        "queen",
    }
    twin_aliases = {
        "twin",
        "双床",
        "双床房",
        "商务双床",
        "商务双床房",
        "标间",
        "标准间",
        "标准双床房",
    }
    suite_aliases = {
        "suite",
        "套房",
        "家庭房",
        "家庭套房",
        "行政套房",
        "行政家庭套房",
        "family",
    }
    if cleaned in king_aliases:
        return RoomType.KING
    if cleaned in twin_aliases:
        return RoomType.TWIN
    if cleaned in suite_aliases:
        return RoomType.SUITE
    if "大床" in cleaned or "king" in cleaned:
        return RoomType.KING
    if "双床" in cleaned or "标间" in cleaned or "twin" in cleaned:
        return RoomType.TWIN
    if "套房" in cleaned or "家庭" in cleaned or "suite" in cleaned:
        return RoomType.SUITE
    return None


def _build_42_rooms() -> list[RoomSpec]:
    rooms: list[RoomSpec] = []

    def add_room(
        room_id: str,
        room_type: RoomType,
        floor: int,
        is_street_facing: bool,
        is_non_smoking: bool,
        features: list[str],
    ) -> None:
        if room_type == RoomType.KING:
            max_occ = MaxOccupancy(adults=2, children=1)
            breakfast = 1
            extra_bed = False
        elif room_type == RoomType.TWIN:
            max_occ = MaxOccupancy(adults=2, children=1)
            breakfast = 2
            extra_bed = True
        else:
            max_occ = MaxOccupancy(adults=3, children=2)
            breakfast = 2
            extra_bed = True

        rooms.append(
            RoomSpec(
                room_id=room_id,
                room_type=room_type,
                room_type_name=ROOM_TYPE_NAMES[room_type],
                floor=floor,
                is_street_facing=is_street_facing,
                is_non_smoking=is_non_smoking,
                base_price=compute_weekday_price(room_type, floor, is_street_facing),
                breakfast_included=breakfast,
                max_occupancy=max_occ,
                extra_bed_allowed=extra_bed,
                features=features,
            )
        )

    # 2F & 3F: 8 rooms per floor (16 total)
    for floor in (2, 3):
        add_room(f"{floor}01", RoomType.KING, floor, True, True, ["独立办公桌"])
        add_room(f"{floor}02", RoomType.KING, floor, True, False, ["独立办公桌"])
        add_room(f"{floor}03", RoomType.KING, floor, True, True, ["独立办公桌"])
        add_room(f"{floor}04", RoomType.KING, floor, False, True, ["独立办公桌"])
        add_room(f"{floor}05", RoomType.KING, floor, False, True, ["独立办公桌"])
        add_room(f"{floor}06", RoomType.TWIN, floor, True, False, ["独立办公桌"])
        add_room(f"{floor}07", RoomType.TWIN, floor, False, True, ["独立办公桌", "可加床"])
        add_room(f"{floor}08", RoomType.TWIN, floor, False, True, ["独立办公桌", "可加床"])

    # 4F & 5F: 10 rooms per floor (20 total, all non-smoking)
    for floor in (4, 5):
        add_room(f"{floor}01", RoomType.KING, floor, True, True, ["独立办公桌"])
        add_room(f"{floor}02", RoomType.KING, floor, True, True, ["独立办公桌"])
        add_room(f"{floor}03", RoomType.KING, floor, False, True, ["独立办公桌"])
        add_room(f"{floor}04", RoomType.KING, floor, False, True, ["独立办公桌"])
        add_room(f"{floor}05", RoomType.KING, floor, False, True, ["独立办公桌", "浴缸"])
        add_room(f"{floor}06", RoomType.TWIN, floor, True, True, ["独立办公桌"])
        add_room(f"{floor}07", RoomType.TWIN, floor, True, True, ["独立办公桌"])
        add_room(f"{floor}08", RoomType.TWIN, floor, False, True, ["独立办公桌", "可加床"])
        add_room(f"{floor}09", RoomType.TWIN, floor, False, True, ["独立办公桌", "可加床"])
        add_room(
            f"{floor}10", RoomType.SUITE, floor, False, True, ["客厅", "浴缸", "可加床"]
        )

    # 6F: 6 rooms (all non-smoking, quiet, city view)
    add_room("601", RoomType.TWIN, 6, False, True, ["城景视野", "独立办公桌", "可加床"])
    add_room("602", RoomType.TWIN, 6, False, True, ["城景视野", "独立办公桌", "可加床"])
    for rid in ("603", "604", "605", "606"):
        add_room(rid, RoomType.SUITE, 6, False, True, ["城景视野", "客厅", "浴缸", "可加床"])

    return rooms


ROOMS_CATALOG: list[RoomSpec] = _build_42_rooms()
ROOMS_BY_ID: dict[str, RoomSpec] = {room.room_id: room for room in ROOMS_CATALOG}


HOTEL_PROFILE: dict[str, Any] = {
    "name": HOTEL_NAME,
    "english_name": "Yunqi Boutique Design Hotel",
    "tagline": "杭州市中心安静好睡的设计感精品酒店，支持个人 AI 助手直连查询与预订",
    "address": "浙江省杭州市西湖区文三路 268 号（近地铁 2 号线学院路站 B 口）",
    "city": "杭州",
    "timezone": "Asia/Shanghai",
    "total_rooms": 42,
    "floors": "2F–6F",
    "check_in_time": "14:00",
    "check_out_time": "12:00",
    "contact": {
        "phone": HOTEL_PHONE,
        "service_hours": "24 小时前台",
    },
    "gps": {
        "wgs84": {"lat": 30.278412, "lng": 120.132815},
        "gcj02": {"lat": 30.276038, "lng": 120.137562},
    },
    "location_transit": {
        "address": "浙江省杭州市西湖区文三路 268 号",
        "gps": {
            "wgs84": {"lat": 30.278412, "lng": 120.132815},
            "gcj02": {"lat": 30.276038, "lng": 120.137562},
        },
        "subway": [
            {
                "line": "地铁 2 号线",
                "station": "学院路站 B 口",
                "distance_m": 320,
                "walk_minutes": 4,
            },
            {
                "line": "地铁 10 号线",
                "station": "学院路站 D 口",
                "distance_m": 410,
                "walk_minutes": 5,
            },
        ],
        "bus": [
            {"station": "九莲新村站", "lines": ["15路", "74路", "179路"], "walk_minutes": 2}
        ],
        "hubs": [
            {"name": "杭州东站", "taxi_minutes": 25, "subway_minutes": 32},
            {"name": "杭州西湖景区（断桥）", "taxi_minutes": 15, "subway_minutes": 22},
            {"name": "杭州萧山国际机场", "taxi_minutes": 45, "subway_minutes": 65},
        ],
        "driving_tips": "沿文三路西向东行驶过学院路路口 150 米即见酒店地库入口，住客凭车牌免费停车。",
    },
    "amenities": {
        "gym": {
            "available": True,
            "location": "2F 东侧",
            "hours": "06:30–22:30",
            "free_for_guests": True,
            "equipment": ["跑步机", "椭圆机", "哑铃架", "瑜伽垫"],
        },
        "parking": {
            "available": True,
            "location": "B1 地下车库",
            "total_spaces": 36,
            "ev_chargers": 8,
            "free_for_guests": True,
            "reservable": True,
            "note": "住客免费停车，含 8 个快充桩；如需预留车位可在预订备注中说明。",
        },
        "laundry": {
            "available": True,
            "location": "3F 自助洗衣房",
            "hours": "24 小时开放",
            "free_for_guests": True,
            "details": "配洗烘一体机与挂烫机，免费提供洗衣液。",
        },
        "bar": {
            "available": True,
            "name": "云栖微醺大堂吧",
            "location": "1F 大堂",
            "hours": "18:00–23:30",
            "details": "供应精酿啤酒、手冲咖啡与特调无酒精饮品，住客享 85 折。",
        },
    },
    "policies": {
        "check_in": "14:00 起办理入住",
        "check_out": "12:00 前办理退房",
        "early_check_in": "视当天房态情况，最早 10:00 免费办理；建议提前备注预约。",
        "late_check_out": "延迟至 14:00 免费（视房态），延迟至 18:00 收半日房费，超过 18:00 按全天计费。",
        "cancellation": "待支付订单可随时取消；已确认订单在入住前一天 18:00 前免费取消并退还模拟支付款项，超时不可自助取消（请联系前台）。",
        "extra_bed": f"加床 ¥{EXTRA_BED_PRICE_PER_NIGHT}/晚，仅限商务双床房与行政家庭套房，雅致大床房不可加床。",
        "crib": "婴儿床免费提供，数量有限，需提前在订单备注预约。",
        "extra_breakfast": "加早餐 ¥68/份（大床房默认含 1 份，双床房与套房默认含 2 份）。",
        "pets": "不可携带宠物入住（导盲犬除外）。",
        "invoice": "可开具增值税电子普通发票或专用发票，退房时向前台提供抬头即可。",
        "deposit": "入住时需预授权 ¥500 押金（本验证 Demo 中仅作说明，不真实扣款）。",
        "pricing_rules": "平日价按房型、楼层和是否临街确定；周五晚、周六晚价格上浮 15%（四舍五入到元）；同一订单连住 2 晚及以上整单 9 折（四舍五入到元）。全部价格已含税与服务费。",
        "booking_window": "支持预订今天至未来 30 天内入住，单次最多连住 14 晚，单笔最多 5 间。",
    },
    "room_types": [
        {
            "room_type": "KING",
            "name": "雅致大床房",
            "count": 20,
            "weekday_price_range": "¥580–¥605/晚",
            "breakfast_included": 1,
            "max_occupancy": {"adults": 2, "children": 1},
            "extra_bed_allowed": False,
            "floors": "2F–5F",
            "highlights": "独立办公桌，4F/5F 安静侧 405/505 配浴缸",
        },
        {
            "room_type": "TWIN",
            "name": "商务双床房",
            "count": 16,
            "weekday_price_range": "¥620–¥650/晚",
            "breakfast_included": 2,
            "max_occupancy": {"adults": 2, "children": 1},
            "extra_bed_allowed": True,
            "floors": "2F–6F",
            "highlights": "可加床（加床后最多 3 成人），6F 配城景视野",
        },
        {
            "room_type": "SUITE",
            "name": "行政家庭套房",
            "count": 6,
            "weekday_price_range": "¥1,205–¥1,210/晚",
            "breakfast_included": 2,
            "max_occupancy": {"adults": 3, "children": 2},
            "extra_bed_allowed": True,
            "floors": "4F–6F",
            "highlights": "独立客厅、浴缸、安静禁烟，6F 含城景视野",
        },
    ],
    "faq": [
        {
            "q": "离地铁有多远？怎么去西湖和杭州东站？",
            "a": "步行约 4 分钟（320 米）到地铁 2 号线学院路站 B 口；打车到西湖断桥约 15 分钟，到杭州东站约 25 分钟。",
        },
        {
            "q": "可以免费停车吗？有充电桩吗？能预留车位吗？",
            "a": "住客在 B1 地库免费停车，共有 36 个车位含 8 个快充桩；可登记预留车位需求，届时由前台按车位情况协调。",
        },
        {
            "q": "能提前入住或延迟退房吗？",
            "a": "视当天房态最早可 10:00 免费提前入住；延迟到 14:00 免费，到 18:00 收半日房费。请提前在订单备注预约。",
        },
        {
            "q": "带宝宝可以提供婴儿床或加床吗？",
            "a": "免费提供婴儿床（需提前备注预约）。双床房和套房支持加床 ¥150/晚，大床房空间限制不可加床。",
        },
        {
            "q": "可以带宠物吗？",
            "a": "酒店不可携带宠物入住（导盲犬除外）。",
        },
        {
            "q": "怎么取消订单？什么时候免费？",
            "a": "未支付订单可随时取消；已确认订单在入住前一天 18:00 前可免费取消，超过该时间不可自助取消，请联系前台 0571-8890-2026。",
        },
        {
            "q": "有哪些房型？含几份早餐？",
            "a": "共有 42 间房：雅致大床房 20 间（含 1 份早餐）、商务双床房 16 间（含 2 份早餐）、行政家庭套房 6 间（含 2 份早餐）；额外加早 ¥68/份。",
        },
        {
            "q": "有健身房、洗衣房和酒吧吗？",
            "a": "2F 有免费健身房（06:30–22:30），3F 有 24 小时免费自助洗衣房（带烘干与挂烫），1F 有云栖微醺大堂吧（18:00–23:30，住客 85 折）。",
        },
        {
            "q": "能开发票吗？",
            "a": "可以开具增值税电子普通或专用发票，退房时向前台提供开票抬头即可。",
        },
    ],
}


def search_faq(query: str) -> list[dict[str, str]]:
    """Simple keyword match over hotel FAQ for concierge tool."""
    cleaned = query.strip().lower()
    if not cleaned:
        return list(HOTEL_PROFILE["faq"])
    scored: list[tuple[int, dict[str, str]]] = []
    tokens = [t for t in cleaned.replace("？", " ").replace("?", " ").split() if t]
    for item in HOTEL_PROFILE["faq"]:
        haystack = f"{item['q']} {item['a']}".lower()
        score = sum(1 for tok in tokens if tok in haystack)
        # Also match 2-char Chinese bi-grams for natural Chinese queries without spaces
        if score == 0 and len(cleaned) >= 2:
            for i in range(len(cleaned) - 1):
                if cleaned[i : i + 2] in haystack:
                    score += 1
        if score > 0:
            scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored[:5]] or list(HOTEL_PROFILE["faq"][:3])
