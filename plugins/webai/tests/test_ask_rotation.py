"""ask_llm auto 轮询 + 真自愈 —— 离线回归（不联网、不开浏览器）。

钉住的行为（2026-12 真自愈改造）：
  1. auto 模式某家 AUTH → 阻塞自愈（_wrap_heal 内）失败后**顺手预热**这家
     （prewarm）再轮询下家；agent 拿到下家的正常结果，无感；
  2. auto 模式全挂 → 汇总各家原因报错，**不出现 login.py 指引**（自愈都试过了）；
  3. 显式 provider AUTH → 自愈试过一次 → 直接报"不可用"，不指引自愈；
  4. 自愈成功 → 无感重试一次 → 正常返回（调用次数恰为 2）。
"""
import pytest

from plugins.webai import lib as webai
from plugins.webai.tools import ask_llm as ask_llm_tool


class FakeProv:
    def __init__(self, name, behavior):
        self.name = name
        self.behavior = behavior          # "auth" / "ok" / "auth_then_ok"
        self.calls = 0

    capabilities = {"search"}

    def available(self):
        return True, ""

    def search(self, *a, **k):
        self.calls += 1
        if self.behavior == "auth":
            raise webai.WebAIError(webai.ErrorKind.AUTH, "token dead", provider=self.name)
        if self.behavior == "auth_then_ok" and self.calls == 1:
            raise webai.WebAIError(webai.ErrorKind.AUTH, "token dead", provider=self.name)
        return {"text": f"answer-from-{id(self)}", "references": [], "queries": []}


@pytest.fixture
def wired(monkeypatch):
    """装三家假 provider + 记录自愈/预热调用；清空轮询游标。"""
    fakes = {
        "mimo": FakeProv("mimo", "auth"),
        "deepseek": FakeProv("deepseek", "ok"),
        "glm": FakeProv("glm", "ok"),
    }
    for n, f in fakes.items():
        webai._cache[n] = webai._HealingProvider(n, f)
    monkeypatch.setattr(webai, "_MODULES", {n: n for n in fakes})   # 别让真实后端混进来
    webai._rotate_last = None
    heals, prewarms = [], []
    monkeypatch.setattr(webai, "_blocking_heal",
                        lambda n: heals.append(n) or False)
    monkeypatch.setattr(webai, "prewarm", lambda n: prewarms.append(n))
    return fakes, heals, prewarms


def test_auto_rotates_after_auth_and_prewarms(wired):
    """AUTH → 自愈失败 → 预热上家 → 下家成功，agent 无感。"""
    fakes, heals, prewarms = wired
    out = ask_llm_tool.ask_llm("hi", provider="")
    assert out["success"] is True
    assert out["provider"] == "deepseek"       # mimo 挂 → 轮到下家
    assert heals == ["mimo"], "AUTH 恰好触发一次阻塞自愈"
    assert prewarms == ["mimo"], "换家时顺手预热上家"
    assert fakes["mimo"].calls == 1
    assert webai._rotate_last == "deepseek", "游标推进到成功的那家"


def test_auto_all_dead_reports_without_login_hint(wired):
    """全挂 → 汇总报错，文案里不许出现 login.py 指引。"""
    fakes, _, _ = wired
    for f in fakes.values():
        f.behavior = "auth"
    out = ask_llm_tool.ask_llm("hi", provider="")
    assert out["success"] is False
    assert "没有可用的联网后端" in out["error"]
    assert "login.py" not in out["error"], "自愈都试过了，不再指引自愈"


def test_explicit_provider_auth_reports_unavailable(wired, monkeypatch):
    """显式 provider AUTH → 自愈一次 → 报不可用，不指引自愈。"""
    _, heals, _ = wired
    out = ask_llm_tool.ask_llm("hi", provider="mimo")
    assert out["success"] is False
    assert out["error"] == "mimo 不可用（凭据失效，自动恢复失败）"
    assert heals == ["mimo"], "显式调用也自愈一次"


def test_heal_success_retries_once_silently(monkeypatch):
    """自愈成功 → 无感重试一次 → 正常返回（总调用 2 次）。"""
    f = FakeProv("mimo", "auth_then_ok")
    webai._cache["mimo"] = webai._HealingProvider("mimo", f)
    webai._rotate_last = None
    monkeypatch.setattr(webai, "_blocking_heal", lambda n: True)
    out = ask_llm_tool.ask_llm("hi", provider="mimo")
    assert out["success"] is True
    assert f.calls == 2, "自愈成功后恰好重试一次"