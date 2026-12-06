"""看板拖拽落点与协作排序 —— 纯 Python 领域模型。

六个核心修复点（对应题目描述）：

1. ``knb_drop_hit``       落点按元素命中：用卡片矩形 / 命中元素判断落点，
                          不依赖裸指针坐标与行索引，容器滚动后不偏移。
2. ``knb_scroll_cap``     滚动按速度上限：边缘停留的加速度收敛到上限，
                          卡片不会飞出列表。
3. ``knb_position_commit`` 提交按元素位置：操作载荷携带 cardId / anchorId，
                          不按数组索引提交，并发移动不会互换。
4. ``knb_undo_owner``     撤销按操作归属：只回滚本用户（本会话）的操作，
                          其他用户的移动保持不动。
5. ``knb_overlay_page``   浮层按页面归属：视图 / 页面切换时清理属于旧页面
                          的拖拽浮层。
6. ``knb_stable_order``   排序按稳定次序：order 相等时以 cardId 为确定性
                          次序键，任何输入下结果一致。

其余 9 个函数为看板加载、构建、渲染、校验、指标、审计、降级、确定性与
事件重放支撑入口。
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量与小工具
# ---------------------------------------------------------------------------

MAX_SCROLL_SPEED = 600.0          # 自动滚动速度上限（像素 / 秒）
DEFAULT_SCROLL_SPEED = 120.0      # 进入边缘滚动区的基础速度
SCROLL_RAMP = 24.0                # 每停留一秒的加速度（像素 / 秒^2）
DEFAULT_SCROLL_ZONE = 80.0        # 边缘滚动区厚度（像素）

_DUMMY_PREFIX = "__dummy__"


def _num(value: Any, default: float = 0.0) -> float:
    """尽量把值转成 float，失败时回退默认值。"""
    if isinstance(value, bool):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _ident(value: Any) -> str:
    """把任意标识量转成稳定字符串（None -> 空串）。"""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _seq(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _first_present(mapping: Dict[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if isinstance(mapping, dict) and key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


# ---------------------------------------------------------------------------
# 数据规范化
# ---------------------------------------------------------------------------

def _card_id_of(item: Any) -> str:
    if isinstance(item, dict):
        return _ident(_first_present(item, ("id", "cardId", "key"), ""))
    return _ident(item)


def _normalize_card(item: Any) -> Dict[str, Any]:
    if isinstance(item, dict):
        card = dict(item)
    else:
        card = {"id": _ident(item)}
    card["id"] = _ident(_first_present(card, ("id", "cardId", "key"), ""))
    card["title"] = _ident(_first_present(card, ("title", "name"), card["id"]))
    card["order"] = _num(_first_present(card, ("order", "position", "sort"), 0.0))
    return card


def _normalize_column(item: Any, index: int) -> Dict[str, Any]:
    if isinstance(item, dict):
        col = dict(item)
    else:
        col = {"id": _ident(item)}
    col["id"] = _ident(_first_present(col, ("id", "columnId", "key"), f"col-{index}"))
    col["title"] = _ident(_first_present(col, ("title", "name"), col["id"]))
    ids = _first_present(col, ("cardIds", "cards", "items"), [])
    col["cardIds"] = [_card_id_of(c) for c in _seq(ids)]
    if "wipLimit" in col and col["wipLimit"] is not None:
        col["wipLimit"] = int(_num(col["wipLimit"], 0))
    return col


def _as_board(state: Any) -> Dict[str, Any]:
    """把任意输入规范化为内部看板结构；脏输入降级为空看板而不是抛异常。"""
    board: Dict[str, Any] = {
        "boardId": "board",
        "name": "",
        "columns": [],
        "cards": {},
        "history": [],
        "pageId": "",
    }
    if state is None:
        return board
    if isinstance(state, dict):
        nested = state.get("board")
        if isinstance(nested, dict):
            state = nested
        board["boardId"] = _ident(_first_present(state, ("boardId", "id"), "board"))
        board["name"] = _ident(_first_present(state, ("name", "title"), ""))
        board["pageId"] = _ident(state.get("pageId", ""))
        raw_cols = state.get("columns", [])
        raw_cards = state.get("cards", {})
        board["history"] = list(_seq(state.get("history", [])))
    elif isinstance(state, (list, tuple)):
        raw_cols = state
        raw_cards = {}
    else:
        return board

    board["columns"] = [
        _normalize_column(col, idx) for idx, col in enumerate(_seq(raw_cols))
    ]

    cards: Dict[str, Dict[str, Any]] = {}
    if isinstance(raw_cards, dict):
        for key, val in raw_cards.items():
            card = _normalize_card(val if isinstance(val, dict) else {"id": key})
            if not card["id"]:
                card["id"] = _ident(key)
            cards[card["id"]] = card
    else:
        for item in _seq(raw_cards):
            card = _normalize_card(item)
            if card["id"]:
                cards[card["id"]] = card

    # 列里引用了但 cards 表缺失的卡片，补占位卡片，避免悬空引用。
    for col in board["columns"]:
        for cid in col["cardIds"]:
            cards.setdefault(cid, {"id": cid, "title": cid, "order": 0.0})
    board["cards"] = cards
    return board


def _clone(board: Dict[str, Any]) -> Dict[str, Any]:
    return deepcopy(board)


def _find_column(board: Dict[str, Any], column_id: Any) -> Optional[Dict[str, Any]]:
    cid = _ident(column_id)
    for col in board["columns"]:
        if col["id"] == cid:
            return col
    return None


def _locate_card(board: Dict[str, Any], card_id: Any) -> Tuple[Optional[Dict[str, Any],], int]:
    cid = _ident(card_id)
    for col in board["columns"]:
        if cid in col["cardIds"]:
            return col, col["cardIds"].index(cid)
    return None, -1


def _snapshot_pos(board: Dict[str, Any], card_id: str) -> Optional[Dict[str, Any]]:
    col, idx = _locate_card(board, card_id)
    if col is None:
        return None
    return {"columnId": col["id"], "index": idx}


# ---------------------------------------------------------------------------
# 1. 落点按元素命中
# ---------------------------------------------------------------------------

def _rect_of(rect: Any) -> Optional[Dict[str, float]]:
    if isinstance(rect, dict):
        get = rect.get
    elif isinstance(rect, (list, tuple)) and len(rect) >= 4:
        # (x, y, width, height) 元组形式
        x, y, w, h = rect[:4]
        get = lambda k, d=None: {"x": x, "y": y, "width": w, "height": h}.get(k, d)
    else:
        return None
    x = _num(get("x", get("left", 0.0)))
    y = _num(get("y", get("top", 0.0)))
    w = _num(get("width", get("w", 0.0)))
    h = _num(get("height", get("h", 0.0)))
    return {"x": x, "y": y, "bottom": y + h, "right": x + w, "height": h}


def _rects_from_payload(payload: Any) -> List[Dict[str, Any]]:
    """从多种入参形态中抽取卡片矩形列表。

    支持：[{cardId, rect:{x,y,width,height}}, ...]、{cardId: rect}、
    或直接给 rect 列表（按列内顺序）。
    """
    out: List[Dict[str, Any]] = []
    if isinstance(payload, dict):
        iterator: Iterable[Any] = payload.items()
        for key, val in iterator:
            rect = _rect_of(val)
            if rect is not None:
                out.append({"cardId": _ident(key), "rect": rect})
        return out
    for idx, item in enumerate(_seq(payload)):
        if isinstance(item, dict) and "rect" in item:
            rect = _rect_of(item["rect"])
            cid = _ident(_first_present(item, ("cardId", "id", "key"), f"{_DUMMY_PREFIX}{idx}"))
        else:
            rect = _rect_of(item)
            cid = f"{_DUMMY_PREFIX}{idx}"
        if rect is not None:
            out.append({"cardId": cid, "rect": rect})
    return out


def knb_drop_hit(board: Any = None,
                 column_id: Any = None,
                 dragged_id: Any = None,
                 pointer: Optional[Dict[str, Any]] = None,
                 rects: Any = None,
                 hit_element: Any = None) -> Dict[str, Any]:
    """按元素命中判断拖拽落点。

    用法::

        knb_drop_hit(board, column_id, dragged_id, pointer, rects,
                     hit_element=None)

    ``pointer`` 为 ``{"x", "y"}``；``rects`` 是列内各卡片的视口矩形
    （已经是相对视口的坐标，等价于浏览器 elementFromPoint 的命中模型，
    因此容器滚动后指针仍命中正确元素，不会整体偏移一行）。
    ``hit_element`` 可显式给出 elementFromPoint 命中的卡片 id；缺省时
    用矩形包含关系自行命中，并按命中卡片的中线决定插在它前面还是后面。

    返回 ``{"columnId", "cardId", "placement", "hit"}``；未命中任何卡片
    时落到列尾。
    """
    board = _as_board(board)
    column_id = _ident(column_id)
    dragged_id = _ident(dragged_id)
    pointer = pointer if isinstance(pointer, dict) else {}
    px = _num(pointer.get("x", 0.0))
    py = _num(pointer.get("y", 0.0))
    hit_element = _ident(hit_element) if hit_element is not None else ""

    column = _find_column(board, column_id)
    result: Dict[str, Any] = {
        "columnId": column_id,
        "cardId": None,
        "placement": "end",
        "hit": None,
    }
    if column is None:
        result["placement"] = "rejected"
        return result

    rects = _rects_from_payload(rects)
    # 矩形未带卡片 id（纯矩形 / 元组输入）且数量与列内卡片一致时，
    # 按列内顺序映射到真实 cardId，使命中结果直接对应元素。
    if rects and all(entry["cardId"].startswith(_DUMMY_PREFIX) for entry in rects):
        if len(rects) == len(column["cardIds"]):
            for entry, cid in zip(rects, column["cardIds"]):
                entry["cardId"] = cid
    target: Optional[Dict[str, Any]] = None

    if hit_element:
        # 显式命中（document.elementFromPoint 的结果），以元素为准。
        for entry in rects:
            if entry["cardId"] == hit_element:
                target = entry
                break

    if target is None:
        # 矩形包含命中：取指针落在其矩形内的最后一张（视觉最上层）卡片。
        for entry in rects:
            rect = entry["rect"]
            if rect["x"] <= px <= rect["right"] and rect["y"] <= py <= rect["bottom"]:
                target = entry

    if target is None:
        # 没命中卡片：插入列尾（仍属于按元素列容器命中，而非按索引猜测）。
        result["cardId"] = column["cardIds"][-1] if column["cardIds"] else None
        result["placement"] = "end" if column["cardIds"] else "empty"
        return result

    rect = target["rect"]
    midpoint = rect["y"] + rect["height"] / 2.0
    placement = "before" if py < midpoint else "after"
    result.update({"cardId": target["cardId"], "placement": placement, "hit": target["cardId"]})
    return result


# ---------------------------------------------------------------------------
# 2. 滚动按速度上限
# ---------------------------------------------------------------------------

def knb_scroll_cap(distance_to_edge: Any = None,
                   dwell_seconds: Any = 0.0,
                   zone: Any = DEFAULT_SCROLL_ZONE,
                   max_speed: Any = MAX_SCROLL_SPEED,
                   direction: Any = 1) -> Dict[str, Any]:
    """计算拖拽期间容器自动滚动速度，带加速度收敛与硬上限。

    用法::

        knb_scroll_cap(distance_to_edge=None, dwell_seconds=0.0,
                       zone=DEFAULT_SCROLL_ZONE, max_speed=MAX_SCROLL_SPEED,
                       direction=1)

    指针进入边缘滚动区（距边缘 ``zone`` 像素内）才滚动；停留越久速度
    线性增加，但 ``min(base + ramp * t, max_speed)`` 保证有上限，
    长时间停在边缘也不会让卡片飞出列表。
    """
    distance = distance_to_edge
    dwell = _num(dwell_seconds, 0.0)
    zone = _num(zone, DEFAULT_SCROLL_ZONE) if zone is not None else DEFAULT_SCROLL_ZONE
    max_speed = _num(max_speed, MAX_SCROLL_SPEED) if max_speed is not None else MAX_SCROLL_SPEED
    direction = _num(direction, 1.0) if direction is not None else 1.0

    zone = max(zone, 1.0)
    max_speed = max(max_speed, 0.0)
    dwell = max(dwell, 0.0)
    sign = -1.0 if direction < 0 else 1.0

    active = distance is not None and _num(distance, zone + 1.0) <= zone
    if not active:
        return {"active": False, "speed": 0.0, "capped": False, "maxSpeed": max_speed}

    # 越靠近边缘速度基数越大（0~1 的深度因子），再叠加停留加速度。
    depth = max(0.0, min(1.0, 1.0 - _num(distance) / zone))
    raw = DEFAULT_SCROLL_SPEED * (0.5 + 0.5 * depth) + SCROLL_RAMP * dwell
    capped = raw > max_speed
    speed = sign * min(raw, max_speed)
    return {"active": True, "speed": speed, "capped": capped, "maxSpeed": max_speed}


# ---------------------------------------------------------------------------
# 3. 提交按元素位置
# ---------------------------------------------------------------------------

def knb_position_commit(board: Any = None,
                        card_id: Any = None,
                        column_id: Any = None,
                        anchor_id: Any = None,
                        placement: Any = "end",
                        actor: Any = "local",
                        position: Any = None) -> Dict[str, Any]:
    """按元素位置（cardId / anchorId）提交移动，而不是按数组索引。

    用法::

        knb_position_commit(board, card_id, column_id, anchor_id=None,
                            placement="end", actor="user", position=None)

    生成的操作载荷只携带元素标识：``cardId``、``columnId``、
    ``anchorId``、``placement``。其他用户同时移动卡片导致数组索引变化时，
    锚点 id 仍然有效，不会出现两张卡片互换。
    """
    board = _clone(_as_board(board))
    card_id = _ident(card_id)
    column_id = _ident(column_id)
    anchor_id = _ident(anchor_id) if anchor_id is not None else ""
    placement = _ident(placement or "end")
    actor = _ident(actor or "local") if actor is not None else "local"
    if isinstance(position, dict):
        column_id = _ident(position.get("columnId", column_id)) or column_id
        anchor_id = _ident(position.get("cardId", anchor_id))
        placement = _ident(position.get("placement", placement)) or placement

    before = _snapshot_pos(board, card_id)
    target = _find_column(board, column_id)
    if not card_id or target is None:
        return {
            "ok": False,
            "reason": "card_or_column_missing",
            "board": board,
            "operation": None,
        }

    source, _ = _locate_card(board, card_id)
    if source is not None:
        source["cardIds"].remove(card_id)

    if anchor_id and anchor_id in target["cardIds"]:
        anchor_index = target["cardIds"].index(anchor_id)
        insert_at = anchor_index + (1 if placement == "after" else 0)
    else:
        insert_at = len(target["cardIds"])
    target["cardIds"].insert(insert_at, card_id)

    if card_id in board["cards"]:
        board["cards"][card_id]["order"] = float(insert_at)

    after = _snapshot_pos(board, card_id)
    operation = {
        "type": "move",
        "cardId": card_id,
        "columnId": column_id,
        "anchorId": anchor_id or None,
        "placement": placement,
        "actor": actor,
        "before": before,
        "after": after,
    }
    board["history"].append(operation)
    return {"ok": True, "operation": operation, "board": board}


# ---------------------------------------------------------------------------
# 4. 撤销按操作归属
# ---------------------------------------------------------------------------

def knb_undo_owner(board: Any = None, actor: Any = "local") -> Dict[str, Any]:
    """只撤销归属于指定用户 / 会话的最近一次操作。

    用法::

        knb_undo_owner(board, actor="local")

    从历史尾部向前找到第一条 ``actor`` 匹配的 move 操作，按其 ``before``
    快照（元素级 columnId + index）逆放；其他用户的操作原样保留，
    不会被一起撤销。
    """
    board = _clone(_as_board(board))
    actor = _ident(actor or "local") if actor is not None else "local"

    target_index = -1
    for i in range(len(board["history"]) - 1, -1, -1):
        op = board["history"][i]
        if isinstance(op, dict) and op.get("type") == "move" and _ident(op.get("actor")) == actor:
            target_index = i
            break
    if target_index < 0:
        return {"ok": False, "reason": "no_owned_operation", "board": board, "undone": None}

    operation = board["history"].pop(target_index)
    card_id = operation["cardId"]
    col, _ = _locate_card(board, card_id)
    if col is not None:
        col["cardIds"].remove(card_id)

    before = operation.get("before")
    if isinstance(before, dict) and before.get("columnId") is not None:
        dest = _find_column(board, before["columnId"])
        if dest is not None:
            index = max(0, min(int(_num(before.get("index"), 0.0)), len(dest["cardIds"])))
            dest["cardIds"].insert(index, card_id)
            if card_id in board["cards"]:
                board["cards"][card_id]["order"] = float(index)
            undo_record = {
                "type": "undo",
                "cardId": card_id,
                "actor": actor,
                "undoOf": operation,
            }
            board["history"].append(undo_record)
            return {"ok": True, "undone": operation, "board": board, "undo": undo_record}

    # before 快照缺失时的兜底：放回原列末尾。
    fallback_col = col if col is not None else (board["columns"][0] if board["columns"] else None)
    if fallback_col is not None:
        fallback_col["cardIds"].append(card_id)
    return {"ok": True, "undone": operation, "board": board, "undo": None}


# ---------------------------------------------------------------------------
# 5. 浮层按页面归属
# ---------------------------------------------------------------------------

def knb_overlay_page(overlays: Any = None, current_page_id: Any = "") -> Dict[str, Any]:
    """视图 / 页面切换时，按页面归属清理拖拽浮层。

    用法::

        knb_overlay_page(overlays, current_page_id)

    每个浮层带 ``pageId``（或 ``viewId`` / ``routeId``）；属于旧页面的
    浮层一律卸载，属于当前页面的保留。避免绝对定位浮层残留在切换后的页面。
    """
    current_page = _ident(current_page_id)

    overlays = _seq(overlays)
    kept: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    for item in overlays:
        overlay = dict(item) if isinstance(item, dict) else {"id": _ident(item)}
        page = _ident(_first_present(overlay, ("pageId", "viewId", "routeId", "page"), ""))
        overlay["pageId"] = page
        if page == current_page:
            kept.append(overlay)
        else:
            removed.append(overlay)
    return {
        "pageId": current_page,
        "overlays": kept,
        "removed": removed,
        "removedCount": len(removed),
    }


# ---------------------------------------------------------------------------
# 6. 排序按稳定次序
# ---------------------------------------------------------------------------

def _stable_sort_key(card: Dict[str, Any]) -> Tuple[float, str]:
    return (_num(card.get("order"), 0.0), _ident(card.get("id")))


def knb_stable_order(board: Any = None, card_ids: Any = None) -> Dict[str, Any]:
    """对看板卡片做稳定排序。

    用法::

        knb_stable_order(board, card_ids=None)

    排序键为 ``(order, cardId)``：order 相等时以 cardId 字典序兜底，
    保证任何输入、任何平台上结果完全确定（稳定次序）。``card_ids``
    可只排序指定子集；缺省排序全部列。
    """
    board = _clone(_as_board(board))
    only = {_ident(x) for x in _seq(card_ids)} if card_ids is not None else None

    for col in board["columns"]:
        ids = col["cardIds"]
        if only is not None:
            subset = [cid for cid in ids if cid in only]
            subset_set = set(subset)
            subset.sort(key=lambda cid: _stable_sort_key(board["cards"].get(cid, {"id": cid, "order": 0.0})))
            it = iter(subset)
            col["cardIds"] = [next(it) if cid in subset_set else cid for cid in ids]
        else:
            ids.sort(key=lambda cid: _stable_sort_key(board["cards"].get(cid, {"id": cid, "order": 0.0})))
        for idx, cid in enumerate(col["cardIds"]):
            board["cards"].setdefault(cid, {"id": cid, "title": cid, "order": float(idx)})
            board["cards"][cid]["order"] = float(idx)

    return {"board": board, "order": [col["cardIds"] for col in board["columns"]]}


# ---------------------------------------------------------------------------
# 支撑函数：加载 / 构建 / 渲染 / 校验 / 指标
# ---------------------------------------------------------------------------

def load_kanban(source: Any = None) -> Dict[str, Any]:
    """加载看板：接受 dict / 列数组 / JSON 字符串，脏数据安全降级。"""
    if isinstance(source, str):
        try:
            import json

            source = json.loads(source)
        except (ValueError, TypeError):
            source = None
    return _as_board(source)


def build_kanban(columns: Any = None,
                 cards: Any = None,
                 board_id: Any = "board",
                 name: Any = "") -> Dict[str, Any]:
    """从列与卡片规格构建规范化看板。

    用法::

        build_kanban(columns=None, cards=None, board_id="board", name="")
    """
    board_id = board_id if board_id is not None else "board"
    name = name if name is not None else ""

    board = _as_board({"boardId": board_id, "name": name, "columns": columns or [], "cards": cards or []})
    # 构建即给一遍稳定次序，保证初始顺序确定。
    return knb_stable_order(board)["board"]


def render_kanban(board: Any = None) -> Dict[str, Any]:
    """渲染为只含原始类型、键序固定的视图模型（可 JSON 序列化）。"""
    board = _as_board(board)
    columns: List[Dict[str, Any]] = []
    for col in board["columns"]:
        cards = []
        for cid in col["cardIds"]:
            card = board["cards"].get(cid, {"id": cid, "title": cid, "order": 0.0})
            cards.append(
                {
                    "id": cid,
                    "title": _ident(card.get("title", cid)),
                    "order": _num(card.get("order"), 0.0),
                }
            )
        entry = {
            "id": col["id"],
            "title": col["title"],
            "cardIds": list(col["cardIds"]),
            "cards": cards,
            "count": len(col["cardIds"]),
        }
        if col.get("wipLimit") is not None:
            entry["wipLimit"] = col["wipLimit"]
        columns.append(entry)
    return {
        "boardId": board["boardId"],
        "name": board["name"],
        "columns": columns,
        "totalCards": len(board["cards"]),
    }


def validate_kanban(board: Any = None) -> Dict[str, Any]:
    """结构校验：重复卡片、悬空引用、重复列 id、WIP 超限等。"""
    board = _as_board(board)
    errors: List[str] = []
    warnings: List[str] = []

    col_ids = [col["id"] for col in board["columns"]]
    if len(col_ids) != len(set(col_ids)):
        errors.append("duplicate_column_id")

    seen: Dict[str, str] = {}
    for col in board["columns"]:
        for cid in col["cardIds"]:
            if cid in seen:
                errors.append("duplicate_card_reference")
                warnings.append(f"card {cid} appears in {seen[cid]} and {col['id']}")
            else:
                seen[cid] = col["id"]
            if cid not in board["cards"]:
                errors.append("dangling_card_reference")
        limit = col.get("wipLimit")
        if limit is not None and len(col["cardIds"]) > int(limit):
            errors.append("wip_limit_exceeded")
            warnings.append(f"column {col['id']} exceeds WIP {limit}")

    for cid in board["cards"]:
        if cid not in seen:
            warnings.append(f"card {cid} not placed in any column")

    return {"valid": not errors, "errors": errors, "warnings": warnings}


def metrics_kanban(board: Any = None) -> Dict[str, Any]:
    """汇总看板指标。"""
    board = _as_board(board)
    counts = {col["id"]: len(col["cardIds"]) for col in board["columns"]}
    placed = sum(counts.values())
    total = len(board["cards"])
    limits = [col.get("wipLimit") for col in board["columns"] if col.get("wipLimit") is not None]
    return {
        "columns": len(board["columns"]),
        "totalCards": total,
        "placedCards": placed,
        "orphanCards": total - placed,
        "cardsPerColumn": counts,
        "maxColumnLoad": max(counts.values(), default=0),
        "wipBreaches": sum(
            1
            for col in board["columns"]
            if col.get("wipLimit") is not None and len(col["cardIds"]) > int(col["wipLimit"])
        ),
        "wipLimits": limits,
    }


def audit_kanban(board: Any = None) -> Dict[str, Any]:
    """审计操作历史：按 actor / type 统计并校验操作链完整性。"""
    board = _as_board(board)
    history = board["history"]
    by_actor: Dict[str, int] = {}
    by_type: Dict[str, int] = {}
    issues: List[str] = []
    for seq, op in enumerate(history):
        if not isinstance(op, dict):
            issues.append(f"history[{seq}] is not an operation")
            continue
        op_type = _ident(op.get("type", "unknown"))
        actor = _ident(op.get("actor", "unknown"))
        by_type[op_type] = by_type.get(op_type, 0) + 1
        by_actor[actor] = by_actor.get(actor, 0) + 1
        if op_type == "move" and not op.get("cardId"):
            issues.append(f"history[{seq}] move without cardId")
    return {
        "operations": len(history),
        "byActor": by_actor,
        "byType": by_type,
        "issues": issues,
        "valid": not issues,
    }


def fallback_kanban(board: Any = None) -> Dict[str, Any]:
    """脏数据降级：尽量修复看板，修不了则回退到安全空看板。"""
    try:
        board = _as_board(board)
        check = validate_kanban(board)
        if check["valid"]:
            return {"recovered": False, "board": board, "errors": []}

        errors = list(check["errors"])
        # 去重列内重复卡片引用
        for col in board["columns"]:
            deduped: List[str] = []
            for cid in col["cardIds"]:
                if cid not in deduped:
                    deduped.append(cid)
            col["cardIds"] = deduped
        # 未归位的真实卡片放进第一列
        placed = {cid for col in board["columns"] for cid in col["cardIds"]}
        orphans = [cid for cid in board["cards"] if cid not in placed]
        if orphans and board["columns"]:
            board["columns"][0]["cardIds"].extend(orphans)
        recheck = validate_kanban(board)
        return {"recovered": recheck["valid"], "board": board, "errors": errors,
                "remaining": recheck["errors"]}
    except Exception as exc:  # 最后一道防线：任何意外都不允许炸调用方
        return {
            "recovered": False,
            "board": _as_board(None),
            "errors": [f"fatal:{type(exc).__name__}"],
        }


def determinism_kanban(board: Any = None, rounds: Any = 3) -> Dict[str, Any]:
    """确定性检查：同一看板连续渲染 / 排序多次，结果必须逐字节一致。"""
    board = _as_board(board)
    rounds = max(2, int(_num(rounds, 3.0)))

    import json

    outputs = [
        json.dumps(render_kanban(knb_stable_order(deepcopy(board))["board"]), sort_keys=True)
        for _ in range(rounds)
    ]
    first = outputs[0]
    return {
        "deterministic": all(out == first for out in outputs[1:]),
        "rounds": rounds,
        "signature": hash(first) & 0xFFFFFFFF,
    }


def replay_kanban(events: Any = None, initial_board: Any = None) -> Dict[str, Any]:
    """按时间顺序重放事件流，输出最终看板与逐步审计轨迹。

    支持事件类型：snapshot（重置基线）、move / add / remove / reorder /
    scroll（仅记录，不改结构）。
    """
    events = _seq(events)
    board = _as_board(initial_board) if initial_board is not None else _as_board(None)
    trace: List[Dict[str, Any]] = []

    for seq, event in enumerate(events):
        if not isinstance(event, dict):
            trace.append({"seq": seq, "ok": False, "reason": "malformed_event"})
            continue
        etype = _ident(event.get("type", "move"))
        before = render_kanban(board)
        if etype == "snapshot":
            board = _as_board(event.get("board") or event.get("state"))
            ok = True
        elif etype == "move":
            res = knb_position_commit(
                board,
                event.get("cardId"),
                event.get("columnId"),
                event.get("anchorId"),
                event.get("placement", "end"),
                event.get("actor", "replay"),
            )
            ok = res["ok"]
            if ok:
                board = res["board"]
        elif etype == "add":
            board = _clone(board)
            cid = _ident(event.get("cardId"))
            if cid:
                board["cards"].setdefault(
                    cid, _normalize_card(event.get("card") or {"id": cid})
                )
                col = _find_column(board, event.get("columnId"))
                if col is None and board["columns"]:
                    col = board["columns"][0]
                if col is not None and cid not in col["cardIds"]:
                    col["cardIds"].append(cid)
                ok = True
            else:
                ok = False
        elif etype == "remove":
            board = _clone(board)
            cid = _ident(event.get("cardId"))
            col, _ = _locate_card(board, cid)
            if col is not None:
                col["cardIds"].remove(cid)
                board["cards"].pop(cid, None)
            ok = col is not None
        elif etype == "reorder":
            board = knb_stable_order(board, event.get("cardIds"))["board"]
            ok = True
        elif etype == "scroll":
            ok = True  # 视图层事件，结构不变
        else:
            ok = False
        trace.append(
            {
                "seq": seq,
                "type": etype,
                "ok": ok,
                "eventId": event.get("eventId"),
                "changed": before != render_kanban(board),
            }
        )

    return {"board": board, "trace": trace, "applied": sum(1 for t in trace if t["ok"])}
