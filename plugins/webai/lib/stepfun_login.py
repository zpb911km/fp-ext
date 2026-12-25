#!/usr/bin/env python3
"""StepFun（阶跃AI）登录器 —— 打开浏览器让你扫码，登录态自动落盘。

用法：
    python3 <fp数据目录>/public/plugins/webai/lib/stepfun_login.py              # 有头，需要时等你登录
    python3 <fp数据目录>/public/plugins/webai/lib/stepfun_login.py --headless --wait 0
                                                                    # 静默：只试 profile 复用，不等人
产出：
    <数据目录>/stepfun/profile     持久化浏览器 profile（扫码一次后可复用）
    <数据目录>/stepfun/cookies.json  cookie（webai 的 stepfun 后端读它）

支持的登录方式：微信扫码 / 手机号（页面上用哪个都行）。

返回码：0=已登录并落盘 / 2=未检测到登录（静默模式，未等人工）/ 1=出错
（统一入口见同目录 login.py —— 一般不用直接跑本脚本）
"""
import argparse
import base64
import json
import os
import pathlib
import sys
import time

from playwright.sync_api import sync_playwright

try:
    from fp_core.platform_utils import get_data_dir
    DATA = pathlib.Path(get_data_dir())
except Exception:  # noqa: BLE001
    DATA = pathlib.Path.home() / ".local" / "share" / "fp"

ROOT = DATA / "webai" / "stepfun"
PROFILE = ROOT / "profile"
COOKIE_FILE = ROOT / "cookies.json"
WAIT_SECONDS = 600
SILENT_SECONDS = 12
BASE = "https://chat.stepfun.com"


def _access_activated(tok: str) -> bool:
    """Oasis-Token access 段 JWT 是否激活态（登录 vs 游客）。

    ⚠️ stepfun 对**未登录访客也下发 Oasis-Token**：格式同样是 JWT，长度/点数
    都满足"像真的"—— 唯一可靠区分是 access 段 payload 的 ``activated``：
    游客 False / 登录 True（provider 层 refresh_credentials() 同款判据，
    踩坑记录见 stepfun.py §9）。

    旧判据只看格式 → 打开浏览器拿到访客 cookie 就报"✅ 已登录"直接退出，
    **根本不给扫码时间**（用户实测症状）。
    """
    try:
        seg = tok.split("...")[0].split(".")[1]      # access 段的 payload
        seg += "=" * (-len(seg) % 4)
        return json.loads(base64.urlsafe_b64decode(seg)).get("activated") is not False
    except Exception:  # noqa: BLE001  解不出 → 当未登录（绝不误报已登录）
        return False


def read_auth_cookie(ctx) -> dict:
    """取 chat.stepfun.com 的 cookie；Oasis-Token 是登录态标志（游客没有）。

    判据 = 格式 + **activated**：访客也有格式合规的 Oasis-Token（activated:false），
    只看长度/点数会把访客 cookie 当登录态。
    """
    jar = {}
    for c in ctx.cookies():
        if "stepfun" in (c.get("domain") or ""):
            jar[c["name"]] = c["value"]
    tok = jar.get("Oasis-Token") or ""
    return jar if (len(tok) > 80 and tok.count(".") >= 3 and _access_activated(tok)) else {}


def _save(jar: dict) -> None:
    """落盘（**原子替换**）。复用 provider 的 save_cookies —— 写盘只有一处实现。

    为什么不许直接 write_text：provider 每次请求前都要读这个文件，直接写留了一个
    "读到半个 JSON"的窗口 → JSONDecodeError → 被当成「未找到凭据」→ 假的鉴权失败。
    """
    try:
        import stepfun
        if stepfun.save_cookies(jar):
            return
    except Exception:  # noqa: BLE001
        pass
    COOKIE_FILE.write_text(json.dumps(jar, ensure_ascii=False))
    COOKIE_FILE.chmod(0o600)


def _refresh_saved() -> bool:
    """落盘后再调一次 RefreshToken，把 access 段换成新鲜的（best-effort）。

    为什么需要：`Oasis-Token` 的 **access 段只活 ~29 分钟**，profile 里那份可能
    已经到期（页面还没轮到刷新）。provider 层虽然会自愈，但登录器既然刚开过浏览器，
    就顺手把最新凭据存下来 —— 免得"刚登录完就报鉴权失败"。失败不影响主流程。
    """
    try:
        import stepfun                       # 同目录；provider 层已有该能力
        return bool(stepfun.refresh_credentials())
    except Exception:  # noqa: BLE001
        return False


def main(headless: bool = False, wait_seconds: int = WAIT_SECONDS) -> int:
    silent = wait_seconds <= 0
    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE), headless=headless,
            args=["--disable-blink-features=AutomationControlled"],
            viewport={"width": 1300, "height": 880},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(f"{BASE}/chats/new", wait_until="domcontentloaded")
        page.wait_for_timeout(4000)

        if not silent:
            print("请在打开的浏览器里登录（微信扫码 / 手机号均可）…")
            print(f"最多等待 {wait_seconds} 秒。")

        limit = SILENT_SECONDS if silent else wait_seconds
        deadline = time.time() + limit
        jar = read_auth_cookie(ctx)
        while not jar and time.time() < deadline:
            try:
                if page.is_closed():
                    print("❌ 浏览器被关闭，未完成登录")
                    return 1
            except Exception:  # noqa: BLE001
                return 1
            time.sleep(3)
            jar = read_auth_cookie(ctx)

        if not jar:
            print("❌ 静默模式：profile 里没有有效登录态（需要人工扫码）" if silent
                  else "❌ 超时未检测到登录")
            ctx.close()
            return 2 if silent else 1

        print(f"✅ 已登录，cookie {len(jar)} 项"
              + ("（profile 复用成功）" if not silent else ""))
        ROOT.mkdir(parents=True, exist_ok=True)
        _save(jar)
        print(f"cookie 已写入 {COOKIE_FILE}")
        print("access 段已续期" if _refresh_saved() else "⚠️ 未能在本地续期（provider 会在调用时自愈）")
        ctx.close()
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="StepFun 登录器")
    ap.add_argument("--headless", action="store_true", help="无头模式（静默刷新用）")
    ap.add_argument("--wait", type=int, default=WAIT_SECONDS,
                    help="等待人工登录的秒数；0=不等待（静默尝试）")
    a = ap.parse_args()
    sys.exit(main(headless=a.headless, wait_seconds=a.wait))
