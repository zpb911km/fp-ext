"""computer_use 内核：uinput 注入（绝对指针 + 键盘）+ spectacle 截图 + 坐标换算

为什么是 uinput（不是 xdotool / portal）
----------------------------------------
* xdotool 只动 Xwayland 的 X 指针，**全局 Wayland 指针不动**（实测 cursorPos 不变）。
* xdg-desktop-portal.RemoteDesktop 能注入，但要用户每次弹授权框。
* /dev/uinput 直接造虚拟输入设备 → libinput → kwin 当真的键鼠，免授权、免 root
  （zpb 在 input 组，/dev/uinput ACL 已给）。

坐标三层（实测对齐）
--------------------
* 逻辑层：kwin cursorPos 的坐标，布局包围盒 LAYOUT_W×LAYOUT_H = 2571×1536
  （左屏 2560×1440@1.5 → 1707×960，右屏 1920×1080@1.25 旋转 → 864×1536）
* 截图层：spectacle 全景 = 5142×3072 = 逻辑 × 2
* 设备层：ABS_X/ABS_Y ∈ [0, 32767] 线性映射到布局包围盒（实测 16384/32767 → 1286,768）

模型看到的图（发给 LLM 的）会被缩到 SEND_W 宽，模型给的坐标是**该图像素**，
故 send→logical 的换算是 `logical = coord * LAYOUT_W / SEND_W`（等比）。
"""

from __future__ import annotations

import fcntl
import os
import re
import struct
import subprocess
import time

ENV = dict(
    os.environ,
    XDG_RUNTIME_DIR="/run/user/1000",
    WAYLAND_DISPLAY="wayland-0",
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/1000/bus",
)

LAYOUT_W, LAYOUT_H = 2571, 1536      # 逻辑布局包围盒（kwin cursorPos 空间）
SHOT_W, SHOT_H = 5142, 3072          # spectacle 截图像素 = 逻辑 × 2
ABS_MAX = 32767
SEND_W = 1568                        # 发给模型的图宽（Anthropic 长边上限 1568）
SEND_H = round(SEND_W * SHOT_H / SHOT_W)   # 937

SHOT_DIR = "/tmp/fp_cu/shots"
os.makedirs(SHOT_DIR, exist_ok=True)

# uinput ioctl 常量
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567

# ── 键码表（evdev，US 布局）──────────────────────────────────────────
_KEYS = {
    "ESC": 1, "ENTER": 28, "TAB": 15, "BACKSPACE": 14, "SPACE": 57, "DELETE": 111,
    "LEFT": 105, "RIGHT": 106, "UP": 103, "DOWN": 108, "HOME": 102, "END": 107,
    "PAGEUP": 104, "PAGEDOWN": 109, "CTRL": 29, "SHIFT": 42, "ALT": 56, "SUPER": 125,
    "CAPSLOCK": 58, "INSERT": 110, "PRINT": 99, "MENU": 127,
    "F1": 59, "F2": 60, "F3": 61, "F4": 62, "F5": 63, "F6": 64,
    "F7": 65, "F8": 66, "F9": 67, "F10": 68, "F11": 87, "F12": 88,
}
_ALIASES = {
    "return": "ENTER", "escape": "ESC", "spacebar": "SPACE", "control": "CTRL",
    "meta": "SUPER", "cmd": "SUPER", "win": "SUPER", "super": "SUPER",
    "arrowup": "UP", "arrowdown": "DOWN", "arrowleft": "LEFT", "arrowright": "RIGHT",
    "page_up": "PAGEUP", "page_down": "PAGEDOWN", "pageup": "PAGEUP", "pagedown": "PAGEDOWN",
    "del": "DELETE", "bs": "BACKSPACE", "ins": "INSERT",
}
# evdev 键码（US 布局）：字母不是顺序的！
_LETTERS = {}
_LETTERS.update(dict(zip("qwertyuiop", range(16, 26))))
_LETTERS.update(dict(zip("asdfghjkl", range(30, 39))))
_LETTERS.update(dict(zip("zxcvbnm", range(44, 51))))
_DIGITS = {c: 2 + i for i, c in enumerate("1234567890")}

CHARMAP: dict[str, tuple[int, bool]] = {}
for _c, _k in _DIGITS.items():
    CHARMAP[_c] = (_k, False)
for _c, _k in _LETTERS.items():
    CHARMAP[_c] = (_k, False)
    CHARMAP[_c.upper()] = (_k, True)
for _a, _b, _k in [
    ("1", "!", 2), ("2", "@", 3), ("3", "#", 4), ("4", "$", 5), ("5", "%", 6),
    ("6", "^", 7), ("7", "&", 8), ("8", "*", 9), ("9", "(", 10), ("0", ")", 11),
    ("-", "_", 12), ("=", "+", 13), ("[", "{", 26), ("]", "}", 27), ("\\", "|", 43),
    (";", ":", 39), ("'", '"', 40), ("`", "~", 41), (",", "<", 51), (".", ">", 52),
    ("/", "?", 53),
]:
    CHARMAP[_a] = (_k, False)
    CHARMAP[_b] = (_k, True)
CHARMAP[" "] = (57, False)


def keycode(name: str) -> int:
    """按键名 → evdev code。接受 'Return' / 'ctrl' / 'Page_Down' / 'a' 等写法。"""
    raw = name.strip()
    n = raw.upper().replace(" ", "").replace("_", "")
    if n in _KEYS:
        return _KEYS[n]
    low = raw.lower().replace(" ", "").replace("_", "")
    if low in _ALIASES:
        return _KEYS[_ALIASES[low]]
    if len(raw) == 1:
        if raw in CHARMAP:
            return CHARMAP[raw][0]
        if raw.lower() in _LETTERS:
            return _LETTERS[raw.lower()]
        if raw in _DIGITS:
            return _DIGITS[raw]
    raise KeyError(f"未知按键: {name!r}")


def parse_combo(spec: str) -> list[int]:
    """'ctrl+shift+s' → [29, 42, 31]；单个 'Return' → [28]。"""
    parts = [p for p in re.split(r"[+]", spec) if p.strip()]
    if not parts:
        return []
    return [keycode(p) for p in parts]


# ── uinput 设备 ─────────────────────────────────────────────────────

class AbsPointer:
    """绝对指针：logical 坐标 → ABS_X/ABS_Y；支持移动/按键/drag/滚轮"""

    def __init__(self, name: bytes = b"fp-absptr"):
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        self.fd = fd
        fcntl.ioctl(fd, UI_SET_EVBIT, 1)   # EV_KEY
        fcntl.ioctl(fd, UI_SET_EVBIT, 3)   # EV_ABS
        fcntl.ioctl(fd, UI_SET_EVBIT, 2)   # EV_REL (wheel)
        for ax in (0, 1):
            fcntl.ioctl(fd, UI_SET_ABSBIT, ax)
            fcntl.ioctl(fd, UI_ABS_SETUP, struct.pack("<H2x6i", ax, 0, 0, ABS_MAX, 0, 0, 0))
        for k in (0x110, 0x111, 0x112):    # BTN_LEFT / RIGHT / MIDDLE
            fcntl.ioctl(fd, UI_SET_KEYBIT, k)
        for rb in (6, 8, 11, 12):  # REL_HWHEEL / REL_WHEEL / REL_WHEEL_HI_RES / REL_HWHEEL_HI_RES
            fcntl.ioctl(fd, UI_SET_RELBIT, rb)
        fcntl.ioctl(fd, UI_DEV_SETUP, struct.pack("<HHHH80sI", 3, 1, 1, 1, name.ljust(80, b"\0"), 0))
        fcntl.ioctl(fd, UI_DEV_CREATE)
        time.sleep(1.0)

    def _ev(self, t: int, c: int, v: int):
        os.write(self.fd, struct.pack("<qqHHi", 0, 0, t, c, v))

    def _sync(self):
        os.write(self.fd, struct.pack("<qqHHi", 0, 0, 0, 0, 0))

    def move(self, logical_x: float, logical_y: float):
        ax = int(round(max(0.0, min(1.0, logical_x / LAYOUT_W)) * ABS_MAX))
        ay = int(round(max(0.0, min(1.0, logical_y / LAYOUT_H)) * ABS_MAX))
        self._ev(3, 0, ax)
        self._ev(3, 1, ay)
        self._sync()
        time.sleep(0.12)

    def button(self, code: int, hold: float = 0.06):
        self._ev(1, code, 1)
        self._sync()
        time.sleep(hold)
        self._ev(1, code, 0)
        self._sync()
        time.sleep(0.05)

    def down(self, code: int):
        self._ev(1, code, 1)
        self._sync()

    def up(self, code: int):
        self._ev(1, code, 0)
        self._sync()

    def click(self, n: int = 1, btn: int = 0x110, gap: float = 0.04):
        for _ in range(n):
            self.button(btn)
            time.sleep(gap)

    def drag(self, x1: float, y1: float, x2: float, y2: float, btn: int = 0x110, steps: int = 8):
        self.move(x1, y1)
        self._ev(1, btn, 1)
        self._sync()
        time.sleep(0.12)
        for i in range(1, steps + 1):
            self.move(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
            time.sleep(0.03)
        self._ev(1, btn, 0)
        self._sync()
        time.sleep(0.1)

    def scroll(self, amount: int, direction: str = "down"):
        """横向滚轮：REL_HWHEEL(7/9)；纵向：REL_WHEEL(6/8)。sign: down/right = 负"""
        axis, hires = (2, 4) if direction in ("left", "right") else (1, 0)
        if direction in ("down", "right"):
            sign = -1
        else:
            sign = 1
        # evdev 常量：REL_WHEEL=8, REL_WHEEL_HI_RES=11；REL_HWHEEL=6, REL_HWHEEL_HI_RES=12
        if axis == 1:
            lo, hi = 8, 11
        else:
            lo, hi = 6, 12
        for _ in range(abs(int(amount))):
            self._ev(2, lo, sign)
            self._ev(2, hi, sign * 120)
            self._sync()
            time.sleep(0.03)

    def close(self):
        fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        os.close(self.fd)


class Keyboard:
    def __init__(self, name: bytes = b"fp-kbd"):
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        self.fd = fd
        fcntl.ioctl(fd, UI_SET_EVBIT, 1)
        for c in range(1, 250):
            fcntl.ioctl(fd, UI_SET_KEYBIT, c)
        fcntl.ioctl(fd, UI_DEV_SETUP, struct.pack("<HHHH80sI", 3, 1, 1, 1, name.ljust(80, b"\0"), 0))
        fcntl.ioctl(fd, UI_DEV_CREATE)
        time.sleep(1.0)

    def _ev(self, t: int, c: int, v: int):
        os.write(self.fd, struct.pack("<qqHHi", 0, 0, t, c, v))

    def _sync(self):
        os.write(self.fd, struct.pack("<qqHHi", 0, 0, 0, 0, 0))

    def tap_code(self, code: int, hold: float = 0.04):
        self._ev(1, code, 1)
        self._sync()
        time.sleep(hold)
        self._ev(1, code, 0)
        self._sync()
        time.sleep(0.04)

    def combo(self, codes: list[int]):
        """按 combo 顺序按下、逆序释放，最后一键单独 tap。"""
        if not codes:
            return
        mods, key = codes[:-1], codes[-1]
        for c in mods:
            self._ev(1, c, 1)
        self._sync()
        time.sleep(0.03)
        self._ev(1, key, 1)
        self._sync()
        time.sleep(0.04)
        self._ev(1, key, 0)
        for c in reversed(mods):
            self._ev(1, c, 0)
        self._sync()
        time.sleep(0.05)

    def hold_codes(self, codes: list[int], dur: float = 1.0):
        for c in codes:
            self._ev(1, c, 1)
        self._sync()
        time.sleep(max(0.0, dur))
        for c in reversed(codes):
            self._ev(1, c, 0)
        self._sync()
        time.sleep(0.05)

    def type_text(self, text: str) -> list[str]:
        """逐字打 ASCII（US 布局）。非 ASCII 字符跳过并返回（中文需输入法）。"""
        shift = _KEYS["SHIFT"]
        skipped: list[str] = []
        for ch in text:
            if ch in CHARMAP:
                c, need = CHARMAP[ch]
                if need:
                    self._ev(1, shift, 1)
                self._ev(1, c, 1)
                self._ev(1, c, 0)
                if need:
                    self._ev(1, shift, 0)
                self._sync()
                time.sleep(0.015)
            else:
                skipped.append(ch)
        return skipped

    def close(self):
        fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        os.close(self.fd)


# ── 进程级单例（造设备要 sleep 1s，别每次调都造）──────────────────────
_ptr: AbsPointer | None = None
_kbd: Keyboard | None = None


def ptr() -> AbsPointer:
    global _ptr
    if _ptr is None:
        _ptr = AbsPointer()
    return _ptr


def kbd() -> Keyboard:
    global _kbd
    if _kbd is None:
        _kbd = Keyboard()
    return _kbd


# ── 截图 ────────────────────────────────────────────────────────────

def _shot_seq() -> int:
    global _seq
    _seq += 1
    return _seq


_seq = 0


def grab_full() -> str:
    """spectacle 全屏 → PNG 路径（5142×3072）。"""
    p = os.path.join(SHOT_DIR, f"full_{int(time.time() * 1000)}.png")
    subprocess.run(
        ["spectacle", "-b", "-n", "-f", "-o", p], env=ENV, capture_output=True, timeout=60
    )
    return p


def to_send(full_png: str, crop: tuple[int, int, int, int] | None = None) -> tuple[str, int, int]:
    """全屏 PNG → 发给模型的 JPEG（缩到 SEND_W 宽）。

    crop=(x0,y0,x1,y1) 为**发送图坐标**（模型看的坐标空间）→ 映射回原图裁切后再缩放。
    返回 (jpeg_path, w, h)。
    """
    from PIL import Image

    im = Image.open(full_png).convert("RGB")
    if crop is not None:
        sx, sy = im.width / SEND_W, im.height / SEND_H
        x0, y0, x1, y1 = crop
        box = (
            max(0, int(x0 * sx)), max(0, int(y0 * sy)),
            min(im.width, int(x1 * sx)), min(im.height, int(y1 * sy)),
        )
        if box[2] - box[0] < 8 or box[3] - box[1] < 8:
            raise ValueError(f"region 太小/越界: {crop}")
        im = im.crop(box)
        # 放大到不超过 SEND_W（小区域放大 1.6x 帮助看清文字）
        if im.width < SEND_W // 2:
            f = (SEND_W // 2) / im.width
            im = im.resize((int(im.width * f), int(im.height * f)), Image.LANCZOS)
    else:
        im = im.resize((SEND_W, SEND_H), Image.LANCZOS)

    out = os.path.join(SHOT_DIR, f"send_{int(time.time() * 1000)}_{_shot_seq()}.jpg")
    im.save(out, "JPEG", quality=82)
    return out, im.width, im.height


# ── 光标位置（kwin scripting）────────────────────────────────────────

def cursor_pos(tag: str = "q") -> tuple[int, int] | None:
    """kwin workspace.cursorPos → (逻辑 x, y)。慢（~0.8s）。"""
    p = os.path.join(SHOT_DIR, f"_cp_{tag}.js")
    with open(p, "w") as f:
        f.write('print("CURPOS", workspace.cursorPos.x, workspace.cursorPos.y)\n')
    subprocess.run(
        ["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadScript", p],
        env=ENV, capture_output=True,
    )
    subprocess.run(
        ["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.start"],
        env=ENV, capture_output=True,
    )
    time.sleep(0.5)
    r = subprocess.run(
        ["journalctl", "--user", "-n", "60", "--since", "-4s"], capture_output=True, text=True
    )
    for line in reversed(r.stdout.splitlines()):
        if "CURPOS" in line:
            try:
                a = line.split("CURPOS")[-1].split()[:2]
                return int(float(a[0])), int(float(a[1]))
            except Exception:
                continue
    return None
