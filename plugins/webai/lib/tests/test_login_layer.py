#!/usr/bin/env python3
"""webai 登录层离线测试 —— 不联网、不启动浏览器、不 spawn 子进程。

跑法::

    cd <data>/public/plugins/webai/lib && python3 tests/test_login_layer.py

覆盖：
  * SPEC 与注册表一致；每家都有登录脚本
  * 四家都有 verify()，且**网络异常 → unknown**（绝不误报 dead → 绝不误触发登录）
  * 认证类文本能被识别（judge 升级 unknown→dead 的那一刀）
  * silent_refresh 的护栏：开关 / 未知 provider / 并发锁
  * 自愈代理：只拦 ask/search/upload/poll；AUTH→**立即失败返回 + 非阻塞后台拉起
    login.py**（成功不回填、不重试）；非 AUTH 不拦
  * 负载均衡：同一后端 new_session 限速（env 可覆盖 / 可整体关闭）
"""

import importlib
import importlib.util
import os
import sys
import time
import types
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)

_ok = _fail = 0
_failed = []


def chk(cond, msg):
    global _ok, _fail
    if cond:
        _ok += 1
    else:
        _fail += 1
        _failed.append(msg)
        print(f"  ✗ {msg}")


def load():
    for k in [k for k in list(sys.modules) if k == "webai" or k.startswith("webai.")]:
        sys.modules.pop(k, None)
    spec = importlib.util.spec_from_file_location(
        "webai", os.path.join(PKG, "__init__.py"), submodule_search_locations=[PKG]
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["webai"] = mod
    spec.loader.exec_module(mod)
    return mod


class _Boom:
    """任何调用都抛指定异常的替身（模拟网络故障 / 鉴权失败）。"""

    def __init__(self, exc):
        self._exc = exc

    def __call__(self, *a, **k):
        raise self._exc

    def __getattr__(self, _k):
        def _raise(*a, **k):
            raise self._exc
        return _raise


def _mk_jwt(payload: dict) -> str:
    """造一个"长得像"的 JWT（不签名 —— 测试只关心 payload 解析）。"""
    import base64
    import json as _json

    def b(o):
        return base64.urlsafe_b64encode(_json.dumps(o).encode()).rstrip(b"=").decode()

    return f"h.{b(payload)}.s"


class _Resp:
    def __init__(self, status, body=None, set_cookie=()):
        self.status_code = status
        self._body = body if body is not None else {}
        headers = type("_H", (), {"getlist": lambda _s, k: list(set_cookie)
                                  if k.lower() == "set-cookie" else []})()
        self.raw = type("_Raw", (), {"headers": headers})()

    def json(self):
        return self._body

    def close(self):
        pass


def test_stepfun_renew(webai, login):
    """§11 免浏览器续期：临期预判 / 401 重试 / **游客态 token 必须拒绝**（全离线）。"""
    import json
    import pathlib
    import tempfile
    import time

    print("== 6. stepfun 免浏览器续期（PROVIDER_SPEC §11）==")
    sf = webai.raw("stepfun")

    tmp = pathlib.Path(tempfile.mkdtemp()) / "cookies.json"
    old_cf, old_req = sf.COOKIE_FILE, sf.requests
    old_sess, old_ref, old_load = sf._session, sf.refresh_credentials, sf.load_cookies

    class _Sess:
        def __init__(self, resp=None, always=None):
            self.cookies = {}
            self._resp, self._always, self.n = resp, always, 0

        def post(self, *a, **k):
            self.n += 1
            return self._always() if self._always else self._resp

    def fake_requests(payload):
        class _R:
            def Session(self_inner):
                return _Sess(_Resp(200, payload))
        return _R()

    orig = {"Oasis-Token": _mk_jwt({"exp": 1}) + "..." + _mk_jwt({"exp": 9})}
    try:
        sf.COOKIE_FILE = tmp
        tmp.write_text(json.dumps(orig))

        # ── 6a. 游客态（200 + activated:false）必须被拒，且不得覆盖原凭据 ──
        sf.requests = fake_requests({
            "accessToken": {"raw": _mk_jwt({"activated": False, "exp": 9999999999})},
            "refreshToken": {"raw": _mk_jwt({"exp": 9999999999})},
        })
        chk(sf.refresh_credentials() is False, "游客态 token（activated:false）被拒绝")
        chk(json.loads(tmp.read_text()) == orig, "拒绝时不覆盖原凭据（防「过期」被刷成「权限不足」）")

        # ── 6b. 激活态 → 续期成功并落盘（access...refresh 两段）──
        good = {
            "accessToken": {"raw": _mk_jwt({"activated": True, "exp": 9999999999})},
            "refreshToken": {"raw": _mk_jwt({"exp": 99999999999})},
        }
        sf.requests = fake_requests(good)
        chk(sf.refresh_credentials() is True, "激活态 token → 续期成功")
        saved = json.loads(tmp.read_text())["Oasis-Token"]
        chk(saved.count("...") == 1 and saved.startswith(good["accessToken"]["raw"]),
            "新凭据按 access...refresh 两段落盘")

        # ── 6c. 401 → 续期 → 重试一次；续期失败则不重试 ──
        state = {"n": 0}

        class _Sess401:
            cookies = {}

            def post(self, *a, **k):
                state["n"] += 1
                return _Resp(401 if state["n"] == 1 else 200, {})

        sf._session = _Sess401
        sf.refresh_credentials = lambda: True
        chk(sf._call("post", "u", json={}).status_code == 200, "401 → 续期 → 重试后成功")
        chk(state["n"] == 2, "恰好重试一次")

        state["n"] = 0
        sf.refresh_credentials = lambda: False
        chk(sf._call("post", "u", json={}).status_code == 401, "续期失败 → 原样返回 401")
        chk(state["n"] == 1, "续期失败不重试")

        # ── 6d. 临期（<90s）→ 发请求前先续期（省掉注定 401 的往返）──
        rented = []

        class _Sess200(_Sess401):
            def post(self, *a, **k):
                state["n"] += 1
                return _Resp(200, {})

        sf._session = _Sess200
        sf.load_cookies = lambda: {"Oasis-Token": _mk_jwt({"exp": int(time.time()) + 10})}
        sf.refresh_credentials = lambda: (rented.append(1), True)[1]
        state["n"] = 0
        sf._call("post", "u", json={})
        chk(rented == [1], "access 临期 → 请求前主动续期")

        sf.load_cookies = lambda: {"Oasis-Token": _mk_jwt({"exp": int(time.time()) + 9999})}
        rented.clear()
        sf._call("post", "u", json={})
        chk(rented == [], "寿命充足 → 不做多余续期")

        # ── 6f. 回归：cookie jar 同名冲突（RequestsCookieJar.get 会抛）不得吞掉续期 ──
        #    真实的坑：s.cookies.get("Oasis-Webid") 抛 CookieConflictError，
        #    被宽 except 吃掉 → 续期"永远失败"→ 每次都退回开浏览器（症状=原病）。
        sf.load_cookies = old_load
        sf.refresh_credentials = old_ref          # ← 前面 6c/6d 的替身必须还原，否则测的是替身
        tmp.write_text(json.dumps(orig))

        class _ConflictJar(dict):
            def get(self, k, *a):
                raise RuntimeError("There are multiple cookies with name, 'Oasis-Webid'")

        class _SessConflict(_Sess):
            def __init__(self):
                super().__init__(_Resp(200, good,
                                       ["Oasis-Webid=webid_from_header; Path=/; HttpOnly"]))
                self.cookies = _ConflictJar()

        class _R:
            def Session(self):
                return _SessConflict()

        sf.requests = _R()
        chk(sf.refresh_credentials() is True, "cookie jar 同名冲突时续期仍成功（不许被静默吞掉）")
        chk(json.loads(tmp.read_text()).get("Oasis-Webid") == "webid_from_header",
            "设备指纹取自 Set-Cookie 响应头（不读会抛冲突的 jar）")

        # ── 6g. 不认识的异常：降级 False，但**必须留痕**（静默失败 = 下一个 bug 温床）──
        import contextlib
        import io

        class _Boom:
            def Session(self):
                raise RuntimeError("boom")

        sf.requests = _Boom()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            got = sf.refresh_credentials()
        chk(got is False, "未知异常 → 降级 False（不向上抛）")
        chk("续期异常" in buf.getvalue(), "未知异常必须打到 stderr（不许静默）")

        # ── 6e. login.silent_refresh 先走本地续期（不再一上来就开浏览器）──
        old_login_renew = login._provider_renew
        old_check = login.check
        old_lock = login._LOCK
        login._LOCK = str(pathlib.Path(tempfile.mkdtemp()) / "login.lock")
        login._provider_renew = lambda n: True
        login.check = lambda n: ("ok", "")
        os.environ.pop("FP_WEBAI_NO_AUTOLOGIN", None)
        try:
            chk(login.silent_refresh("stepfun") is True, "本地续期成功 → silent_refresh 不再开浏览器")
        finally:
            login._provider_renew, login.check = old_login_renew, old_check
            login._LOCK = old_lock
    finally:
        sf.COOKIE_FILE, sf.requests = old_cf, old_req
        sf._session, sf.refresh_credentials, sf.load_cookies = old_sess, old_ref, old_load


def test_stepfun_login_guest_judge(webai, login):
    """6h. 登录脚本判据：访客 token（activated:false）不得当登录态（回归：秒退 bug）。"""
    import importlib.util

    print("== 6h. stepfun 登录脚本：访客 cookie 不得误判已登录 ==")
    spec = importlib.util.spec_from_file_location(
        "stepfun_login", os.path.join(PKG, "stepfun_login.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _Ctx:
        def __init__(self, cookies):
            self._cookies = cookies

        def cookies(self):
            return [{"name": k, "value": v, "domain": "chat.stepfun.com"}
                    for k, v in self._cookies.items()]

    def _two_seg(activated: bool) -> str:
        # 真实 Oasis-Token = accessJWT...refreshJWT（两段 JWT 用 "..." 连接）
        return _mk_jwt({"activated": activated, "exp": 9999999999}) + \
            "..." + _mk_jwt({"exp": 9999999999})

    chk(mod.read_auth_cookie(_Ctx({"Oasis-Token": _two_seg(False)})) == {},
        "访客 token（activated:false）→ 判未登录（等扫码，不秒退）")
    chk(mod.read_auth_cookie(_Ctx({"Oasis-Token": _two_seg(True)})) != {},
        "登录 token（activated:true）→ 判已登录")
    chk(mod.read_auth_cookie(_Ctx({})) == {},
        "无 Oasis-Token → 判未登录")
    chk(mod.read_auth_cookie(_Ctx({"Oasis-Token": "garbage"})) == {},
        "坏格式 token → 判未登录（不抛异常）")

    # provider.available() 同判据：访客态凭据不得报"有凭据"
    import json
    import pathlib
    import tempfile

    sf = webai.raw("stepfun")
    tmp = pathlib.Path(tempfile.mkdtemp()) / "cookies.json"
    old_cf = sf.COOKIE_FILE
    try:
        sf.COOKIE_FILE = tmp
        tmp.write_text(json.dumps({"Oasis-Token": _two_seg(False)}))
        ok, why = sf.available()
        chk(ok is False and "游客态" in why,
            "available()：访客态凭据 → 报未登录（引导重新登录）")
        tmp.write_text(json.dumps({"Oasis-Token": _two_seg(True)}))
        ok, _why = sf.available()
        chk(ok is True, "available()：激活态凭据 → 报可用")
    finally:
        sf.COOKIE_FILE = old_cf


def main():
    if PKG not in sys.path:
        sys.path.insert(0, PKG)          # login.py 是脚本式（import qwen / import core）
    webai = load()
    login = importlib.import_module("login")

    print("== 1. SPEC 与注册表一致 ==")
    chk(set(login.SPEC) == set(webai.names()),
        f"SPEC 覆盖全部 provider（{sorted(login.SPEC)} vs {sorted(webai.names())}）")
    for n, (script, _label) in login.SPEC.items():
        chk(os.path.isfile(os.path.join(PKG, script)), f"{n} 的登录脚本存在：{script}")

    print("== 2. 四家都有 verify()，且离线异常 → unknown（不误报 dead）==")
    for n in webai.names():
        raw = webai.raw(n)
        chk(callable(getattr(raw, "verify", None)), f"{n}.verify() 存在")

    # qwen / glm 走只读 GET
    for n in ("qwen", "glm"):
        raw = webai.raw(n)
        if not hasattr(raw, "_session"):
            continue
        old = raw._session
        raw._session = lambda *a, **k: _Boom(RuntimeError("net down"))
        try:
            st, msg = raw.verify()
        except Exception as e:  # noqa: BLE001
            st, msg = "EXC", str(e)
        finally:
            raw._session = old
        chk(st == "unknown", f"{n}.verify() 网络异常 → unknown（得到 {st}）")

    # stepfun 走 new_session 探针
    raw = webai.raw("stepfun")
    old = raw.new_session
    raw.new_session = _Boom(RuntimeError("network unreachable"))
    try:
        st, msg = raw.verify()
    except Exception as e:  # noqa: BLE001
        st, msg = "EXC", str(e)
    finally:
        raw.new_session = old
    chk(st == "unknown", f"stepfun.verify() 非鉴权失败 → unknown（得到 {st}）")

    # deepseek 是本地自检（安全后端 + 真 Chrome + profile，不联网不发探针）：
    # 后端/浏览器缺失 → unknown（绝不误报 dead → 绝不误触发登录）
    raw = webai.raw("deepseek")
    old_b, old_c = raw.BACKEND, raw._CHROME
    try:
        raw.BACKEND = Path("/nonexistent/backend.py")
        st, msg = raw.verify()
        chk(st == "unknown", f"deepseek.verify() 后端缺失 → unknown（得到 {st}）")
        raw.BACKEND = old_b
        raw._CHROME = Path("/nonexistent/chrome")
        st, msg = raw.verify()
        chk(st == "unknown", f"deepseek.verify() Chrome 缺失 → unknown（得到 {st}）")
    finally:
        raw.BACKEND, raw._CHROME = old_b, old_c

    print("== 3. 认证类文本识别（unknown → dead 的那一刀）==")
    for t in ("Token has expired, please log in again.",
              "登录已过期，请重新登录",
              "401 Unauthorized"):
        chk(login._looks_like_auth("qwen", t), f"识别为凭据失效：{t[:28]!r}")
    for t in ("network unreachable", "Read timed out", "", "HTTP 500: oops"):
        chk(not login._looks_like_auth("qwen", t), f"不误判为凭据失效：{t!r}")

    print("== 4. silent_refresh 的护栏 ==")
    os.environ["FP_WEBAI_NO_AUTOLOGIN"] = "1"
    chk(login.silent_refresh("qwen") is False, "开关打开时不刷新")
    del os.environ["FP_WEBAI_NO_AUTOLOGIN"]
    chk(login.silent_refresh("不存在的后端") is False, "未知 provider 不刷新")
    # 并发锁：同一时刻只允许一个刷新在跑
    fd = login._acquire_lock()
    chk(fd is not None, "能拿到刷新锁")
    chk(login._acquire_lock() is None, "锁已持有时第二次获取失败")
    chk(login.silent_refresh("qwen") is False, "已有刷新在跑时不叠加")
    login._release_lock(fd)
    fd2 = login._acquire_lock()
    chk(fd2 is not None, "释放后能重新拿到锁")
    login._release_lock(fd2)

    print("== 5. 自愈代理：转发 + 只拦指定方法 ==")

    class FakeMod:
        capabilities = {"chat", "search"}
        HELLO = "hi"

        def __init__(self):
            self.calls = 0

        def available(self):
            return True, ""

        def ask(self, *a, **k):
            self.calls += 1
            raise RuntimeError("Token has expired, please log in again.")

        def search(self, *a, **k):
            self.calls += 1
            raise ValueError("nothing to do with auth")

    fake = FakeMod()
    webai._cache["qwen"] = webai._HealingProvider("qwen", fake)
    p = webai.get("qwen")

    chk(p.capabilities == {"chat", "search"}, "普通属性原样转发")
    chk(p.HELLO == "hi", "常量也转发")

    # AUTH → 阻塞自愈一次 → 自愈失败 → 抛 AUTH（工具层报"不可用"）
    heals, spawns = [], []
    real_heal = webai._blocking_heal     # 记下真的 —— 最后要还原（stub 会绕过开关）
    real_spawn = webai._spawn_login
    webai._blocking_heal = lambda n: heals.append(n) or False
    webai._spawn_login = lambda n: spawns.append(n)
    try:
        p.ask("s", "hi")
        chk(False, "AUTH + 自愈失败 → 应抛出")
    except RuntimeError:
        chk(True, "AUTH + 自愈失败 → 抛 AUTH（报不可用）")
    chk(heals == ["qwen"], "AUTH 触发一次阻塞自愈")
    chk(spawns == [], "自愈失败不叠加后台登录")
    chk(fake.calls == 1, "自愈失败不重试（共调用 1 次）")

    # AUTH → 自愈成功 → 无感重试一次 → 成功返回（agent 不知道发生过）
    heals.clear()
    fake2 = FakeMod()

    def ask_ok_once(self, *a, **k):
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("Token has expired, please log in again.")
        return "second-ok"
    fake2.ask = types.MethodType(ask_ok_once, fake2)
    webai._cache["qwen"] = webai._HealingProvider("qwen", fake2)
    p = webai.get("qwen")
    webai._blocking_heal = lambda n: heals.append(n) or True
    out = p.ask("s", "hi")
    chk(out == "second-ok", "自愈成功 → 无感重试并返回结果")
    chk(fake2.calls == 2, "自愈成功后恰好重试一次")
    chk(heals == ["qwen"], "恰好自愈一次")

    # 自愈成功但重试仍 AUTH → 不再自愈（防"login 拿到坏凭据"死循环）
    heals.clear()
    fake3 = FakeMod()

    def ask_always_auth(self, *a, **k):
        self.calls += 1
        raise RuntimeError("Token has expired, please log in again.")
    fake3.ask = types.MethodType(ask_always_auth, fake3)
    webai._cache["qwen"] = webai._HealingProvider("qwen", fake3)
    p = webai.get("qwen")
    try:
        p.ask("s", "hi")
        chk(False, "自愈后重试仍 AUTH → 应抛出")
    except RuntimeError:
        chk(True, "自愈后重试仍 AUTH → 抛 AUTH（不再自愈）")
    chk(fake3.calls == 2, "重试一次后停手")
    chk(heals == ["qwen"], "只自愈一次（防坏凭据死循环）")

    # 非 AUTH 错误：不该自愈（用全新替身，只走 search —— 别让 ask 的 AUTH 计数混进来）
    heals.clear()
    fake4 = FakeMod()
    webai._cache["qwen"] = webai._HealingProvider("qwen", fake4)
    try:
        webai.get("qwen").search("q")
        chk(False, "非 AUTH 错误应原样抛出")
    except ValueError:
        chk(True, "非 AUTH 错误原样抛出")
    chk(heals == [], "非 AUTH 错误不触发自愈")
    chk(fake4.calls == 1, "非 AUTH 错误不重试")

    # 开关能关掉自愈 —— 用**真的** _blocking_heal（上面的 stub 会绕过开关）
    webai._blocking_heal = real_heal
    os.environ["FP_WEBAI_NO_AUTOLOGIN"] = "1"
    healed = []
    try:
        try:
            from .. import login as _login_mod      # pytest 包模式
        except ImportError:
            import login as _login_mod              # 脚本模式（PKG 已在 sys.path）
        real_silent = _login_mod.silent_refresh
        _login_mod.silent_refresh = lambda n: healed.append(n) or True
        try:
            p.ask("s", "hi")   # fake 仍抛 AUTH
            chk(False, "开关打开时 AUTH 应抛出")
        except RuntimeError:
            chk(True, "开关打开时 AUTH → 直接抛出（不自愈）")
        chk(healed == [], "开关打开时不触发 silent_refresh")
    finally:
        os.environ.pop("FP_WEBAI_NO_AUTOLOGIN", None)
        try:
            _login_mod.silent_refresh = real_silent
        except Exception:  # noqa: BLE001
            pass

    # 预热入口：非阻塞拉起（auto 轮询换家时顺手触发上家）
    webai._spawn_login = real_spawn
    spawned = []
    real_popen = webai.subprocess.Popen
    webai.subprocess.Popen = lambda *a, **k: spawned.append(a) or types.SimpleNamespace(poll=lambda: 0)
    try:
        webai.prewarm("qwen")
    finally:
        webai.subprocess.Popen = real_popen
    chk(len(spawned) == 1, "prewarm 非阻塞拉起 login.py 子进程")
    os.environ.pop("FP_WEBAI_NO_AUTOLOGIN", None)

    # ── 负载均衡：仅限制同一后端新建会话频率 ──
    print("== 5b. 负载均衡：同一后端 new_session 限速 ==")
    ns_calls = []

    def fake_ns(*a, **k):
        ns_calls.append(time.time())
        return "sid"

    wrapped = webai._wrap_new_session("qwen", fake_ns)
    os.environ["FP_WEBAI_NS_INTERVAL_QWEN"] = "0.4"
    try:
        webai._ns_last.pop("qwen", None)
        t0 = time.time()
        wrapped()
        wrapped()
        dt = time.time() - t0
        chk(len(ns_calls) == 2, "两次 new_session 都执行")
        chk(dt >= 0.4, f"第二次被限速（间隔 {dt:.2f}s ≥ 0.4s）")
        # 整体开关：关掉后不再等待
        os.environ["FP_WEBAI_NO_BALANCE"] = "1"
        webai._ns_last.pop("qwen", None)
        t0 = time.time()
        wrapped()
        wrapped()
        chk(time.time() - t0 < 0.35, "FP_WEBAI_NO_BALANCE=1 → 不限速")
    finally:
        os.environ.pop("FP_WEBAI_NS_INTERVAL_QWEN", None)
        os.environ.pop("FP_WEBAI_NO_BALANCE", None)

    test_stepfun_renew(webai, login)
    test_stepfun_login_guest_judge(webai, login)

    print(f"\n{'✅' if not _fail else '❌'} {_ok} passed, {_fail} failed")
    if _failed:
        for m in _failed:
            print("   -", m)
    return 1 if _fail else 0


if __name__ == "__main__":
    sys.exit(main())
