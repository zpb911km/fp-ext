"""computer_use 工具的 schema + execute（Anthropic computer-use 全套 action）"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from . import cu_core as cc

TOOL_NAME = "computer_use"

_BTN = {"left": 0x110, "right": 0x111, "middle": 0x112}
_FULL = "full"

_DESC = """控制本机桌面（Linux Wayland）。

**坐标**：所有 coordinate / start_coordinate / region 都用「最近一次截图的那张图的像素坐标」——
即截图返回文本里写的 sent 图尺寸（通常 1568x937），左上角是 (0,0)。
zoom 之后那张放大图自成一套坐标（按它的 w×h 算）；任何一次动作后都会回到全屏图。
动作执行后会自动附一张新截图（不用再单独调 screenshot）。
图上的**黑色区域 = 没有显示器覆盖**（双屏非矩形布局：左屏 2560x1440@1.5，右屏 1920x1080@1.25 旋转），
坐标落在那里指针会被夹到屏幕边缘。

action 一览：
- screenshot                      截全屏（无参数）
- zoom  region=[x0,y0,x1,y1]      对上次截图的一块区域放大重拍（看清小字/图标用）
- wait  duration=秒                等待后截图
- mouse_move  coordinate           移动光标（不点击）
- left_click / right_click / middle_click / double_click / triple_click
                                   可选 coordinate：先移过去再点；不给=原地点击
- left_click_drag  start_coordinate + coordinate   按住左键从 A 拖到 B
- left_mouse_down / left_mouse_up 分步按下/松开
- scroll  scroll_direction=up|down|left|right, scroll_amount=N
                                   可选 coordinate：先移到该点再滚
- type  text=纯文本                逐字键入（仅 ASCII；中文会被跳过并在回执里标出）
                                   ⚠ 本机中文输入法激活时 ASCII 会被转成汉字——先 key "Shift" 切英文再 type
- key  text=组合键                 如 "ctrl+s" / "Return" / "alt+Tab" / "F5" / "Escape"
- hold_key  text=键名 duration=秒  按住不放
- cursor_position                  读当前光标位置（不截图）"""

DEFINITION = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": _DESC,
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "screenshot", "zoom", "wait", "mouse_move",
                        "left_click", "right_click", "middle_click",
                        "double_click", "triple_click",
                        "left_click_drag", "left_mouse_down", "left_mouse_up",
                        "scroll", "type", "key", "hold_key", "cursor_position",
                    ],
                    "description": "要做的动作",
                },
                "coordinate": {
                    "type": "array", "items": {"type": "number"},
                    "description": "[x, y] 截图图像素坐标",
                },
                "text": {"type": "string", "description": "type 的文本 / key 的键名或组合键"},
                "duration": {"type": "number", "description": "wait / hold_key 的秒数"},
                "scroll_direction": {
                    "type": "string", "enum": ["up", "down", "left", "right"],
                },
                "scroll_amount": {"type": "integer", "description": "滚动格数（默认 3）"},
                "start_coordinate": {
                    "type": "array", "items": {"type": "number"},
                    "description": "drag 起点 [x, y]",
                },
                "region": {
                    "type": "array", "items": {"type": "number"},
                    "description": "zoom 的 [x0, y0, x1, y1]（发送图像素）",
                },
            },
            "required": ["action"],
        },
    },
}

# 发送图坐标 ↔ 逻辑坐标
_SX = cc.LAYOUT_W / cc.SEND_W
_SY = cc.LAYOUT_H / cc.SEND_H

# 当前视图：模型看到的那张图可能是 zoom 裁剪放大后的子图。
# view 像素 (u,v) → send 像素 (x,y):  x = x0 + u / k
_VIEW = {"x0": 0.0, "y0": 0.0, "k": 1.0}


def _view_to_send(u: float, v: float) -> tuple[float, float]:
    return _VIEW["x0"] + u / _VIEW["k"], _VIEW["y0"] + v / _VIEW["k"]


def _send_to_view(x: float, y: float) -> tuple[float, float]:
    return (x - _VIEW["x0"]) * _VIEW["k"], (y - _VIEW["y0"]) * _VIEW["k"]


def _xy(coord: Any) -> tuple[float, float] | None:
    if not isinstance(coord, (list, tuple)) or len(coord) < 2:
        return None
    try:
        return float(coord[0]), float(coord[1])
    except (TypeError, ValueError):
        return None


def _logical(coord: Any) -> tuple[float, float]:
    """当前视图坐标 → 逻辑坐标。"""
    p = _xy(coord)
    if p is None:
        raise ValueError("缺 coordinate（[x, y]，截图图像素坐标）")
    sx, sy = _view_to_send(p[0], p[1])
    return sx * _SX, sy * _SY


def _send(logical: tuple[float, float]) -> tuple[int, int]:
    """逻辑坐标 → 当前视图坐标（回执里印 cursor= 用）。"""
    x, y = _send_to_view(logical[0] / _SX, logical[1] / _SY)
    return int(round(x)), int(round(y))


def _attach(full_png: str, header: str, crop: tuple[int, int, int, int] | None = None) -> str:
    """把一张截图变成工具结果文本：header + 尺寸说明 + 图片标记行。"""
    jpg, w, h = cc.to_send(full_png, crop)
    if crop is None:
        _VIEW.update(x0=0.0, y0=0.0, k=1.0)
    else:
        cw = float(crop[2]) - float(crop[0])
        _VIEW.update(x0=float(crop[0]), y0=float(crop[1]), k=(w / cw) if cw else 1.0)
    cp = cc.cursor_pos()
    cptxt = ""
    if cp:
        sx, sy = _send((cp[0], cp[1]))
        cptxt = f" · cursor=({sx},{sy})"
    return (
        f"{header}{cptxt}\n"
        f"截图 {w}x{h}（坐标空间=这张图像素，左上 (0,0)，范围 x∈[0,{w - 1}] y∈[0,{h - 1}]）\n"
        f"[cuimg:{jpg} {w}x{h}]"
    )


async def execute(params: dict[str, Any]) -> str:
    action = (params.get("action") or "").strip()
    try:
        return await asyncio.to_thread(_run, action, params)
    except Exception as e:  # noqa: BLE001
        return f"⚠️ computer_use({action}) 失败: {type(e).__name__}: {e}"


def _run(action: str, params: dict[str, Any]) -> str:
    # ── 读类 ────────────────────────────────────────────────
    if action == "screenshot":
        full = cc.grab_full()
        return _attach(full, "screenshot 已截")

    if action == "zoom":
        region = params.get("region")
        if not isinstance(region, (list, tuple)) or len(region) < 4:
            return "⚠️ zoom 需要 region=[x0,y0,x1,y1]"
        x0, y0, x1, y1 = (float(v) for v in region[:4])
        full = cc.grab_full()
        return _attach(full, f"zoom region=({int(x0)},{int(y0)})-({int(x1)},{int(y1)})", crop=(x0, y0, x1, y1))

    if action == "wait":
        d = float(params.get("duration") or 1.0)
        d = max(0.0, min(d, 100.0))
        time.sleep(d)
        full = cc.grab_full()
        return _attach(full, f"wait {d}s 后")

    if action == "cursor_position":
        cp = cc.cursor_pos()
        if not cp:
            return "光标位置读取失败（kwin scripting 没回数）"
        sx, sy = _send(cp)
        return f"cursor 在逻辑坐标 {cp} → 截图坐标 ({sx},{sy})"

    # ── 指针动作 ─────────────────────────────────────────────
    p = cc.ptr()

    if action == "mouse_move":
        lx, ly = _logical(params.get("coordinate"))
        p.move(lx, ly)
        return _attach(cc.grab_full(), f"mouse_move → logical({lx:.0f},{ly:.0f})")

    if action in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
        btn = "left" if action.startswith(("left", "double", "triple")) else action.split("_")[0]
        n = 2 if action == "double_click" else 3 if action == "triple_click" else 1
        if params.get("coordinate") is not None:
            lx, ly = _logical(params["coordinate"])
            p.move(lx, ly)
        p.click(n=n, btn=_BTN[btn])
        return _attach(cc.grab_full(), f"{action} x{n} @ {params.get('coordinate')}")

    if action == "left_click_drag":
        x1, y1 = _logical(params.get("start_coordinate") or params.get("coordinate"))
        x2, y2 = _logical(params.get("coordinate"))
        p.drag(x1, y1, x2, y2)
        return _attach(cc.grab_full(), f"drag ({x1:.0f},{y1:.0f}) → ({x2:.0f},{y2:.0f})")

    if action == "left_mouse_down":
        p.down(_BTN["left"])
        return _attach(cc.grab_full(), "left_mouse_down")

    if action == "left_mouse_up":
        p.up(_BTN["left"])
        return _attach(cc.grab_full(), "left_mouse_up")

    if action == "scroll":
        if params.get("coordinate") is not None:
            lx, ly = _logical(params["coordinate"])
            p.move(lx, ly)
        d = params.get("scroll_direction") or "down"
        amt = int(params.get("scroll_amount") or 3)
        p.scroll(amt, d)
        return _attach(cc.grab_full(), f"scroll {d} x{amt} @ {params.get('coordinate')}")

    # ── 键盘 ────────────────────────────────────────────────
    k = cc.kbd()

    if action == "type":
        text = params.get("text") or ""
        skipped = k.type_text(text)
        extra = f" · 跳过非ASCII: {''.join(skipped)!r}" if skipped else ""
        return _attach(cc.grab_full(), f"type {len(text)} 字符{extra}")

    if action == "key":
        spec = params.get("text") or ""
        codes = cc.parse_combo(spec)
        if not codes:
            return "⚠️ key 需要 text（如 'ctrl+s' / 'Return'）"
        k.combo(codes)
        return _attach(cc.grab_full(), f"key {spec!r}")

    if action == "hold_key":
        spec = params.get("text") or ""
        dur = float(params.get("duration") or 1.0)
        codes = cc.parse_combo(spec)
        if not codes:
            return "⚠️ hold_key 需要 text"
        k.hold_codes(codes, dur)
        return _attach(cc.grab_full(), f"hold_key {spec!r} {dur}s")

    return f"⚠️ 未知 action: {action!r}"
