"""computer_use 插件 — 把 Anthropic computer-use 工具组接进 FP

两件事
------
1. **工具**：ON_INIT 时 `registry.register_tool("computer_use", ...)`（单工具 + action 枚举，
   等价 Anthropic 的 computer 工具 schema）。实现在 tool.py / cu_core.py。
2. **图进上下文**：工具结果只是**文本 + 一行标记** `[cuimg:<jpg路径> <w>x<h>]`；
   本插件在 ON_BEFORE_LLM_CALL 把带标记的 tool 消息换成 content parts
   （text + image_url data-uri），模型这才能看到截图。

为什么不在 execute 里直接返回 parts
-----------------------------------
`io.tool_result(result)` → WebSocket 事件、`result[:5000]`、会话落盘都假定是 str。
返回 str + 钩子改写 = 只动 LLM 侧的请求面，展示层/前端零影响。

为什么只留最后 KEEP 张
----------------------
`modified_messages` 是**写回 _conv（永久）**的，一张 1568 宽 JPEG ≈ 130KB base64
≈ 950 prompt token，而且每轮重发。一轮 computer use 15 步若都留着 = 14K token 白烧。
所以只把**最近 KEEP 张**转成图片 parts，更早的退回文本占位（并告知模型已省略）。
"""

from __future__ import annotations

import base64
import os
import re
from typing import Any

from fp_core.core.lifecycle import HookContext, LifecycleHook, LifecycleManager
from fp_core.plugins.base.plugin import Plugin

from . import tool as cu_tool

MARKER_RE = re.compile(r"\[cuimg:(\S+)\s+(\d+)x(\d+)\]")
KEEP = 1  # 上下文里最多保留几张真图

_B64_CACHE: dict[str, str] = {}


def _b64(path: str) -> str | None:
    if path in _B64_CACHE:
        return _B64_CACHE[path]
    try:
        with open(path, "rb") as f:
            s = base64.b64encode(f.read()).decode()
    except OSError:
        return None
    _B64_CACHE[path] = s
    return s


def _content_text(content: Any) -> str:
    """把 content 归一化成纯文本（parts 列表取 text 段）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                out.append(str(part.get("text") or ""))
        return "\n".join(out)
    return ""


def _has_image(content: Any) -> bool:
    return isinstance(content, list) and any(
        isinstance(p, dict) and p.get("type") in ("image_url", "image") for p in content
    )


class ComputerUsePlugin(Plugin):
    name = "computer_use"
    version = "0.1.0"

    def __init__(self, config: Any = None):
        super().__init__(config)
        self._tool_registered = False
        self._tool_registry: Any = None
        self._converted = 0  # 诊断：累计转图次数

    # ── 生命周期 ────────────────────────────────────────────────

    def on_register(self, lifecycle: LifecycleManager):
        lifecycle.register(
            LifecycleHook.ON_INIT, self._on_init, priority=70, name="computer_use_init"
        )
        lifecycle.register(
            LifecycleHook.ON_BEFORE_LLM_CALL,
            self._on_before_llm_call,
            priority=90,  # 排在 ctx_trim_hint(100) 之前：先转图，再由它判断长度
            name="computer_use_before_call",
        )

    def on_unregister(self):
        if self._tool_registered and self._tool_registry is not None:
            try:
                self._tool_registry.unregister_tool(cu_tool.TOOL_NAME)
            except Exception:
                pass
        self._tool_registered = False
        self._tool_registry = None

    async def _on_init(self, ctx: HookContext, **kwargs: Any) -> HookContext:
        registry = kwargs.get("tool_registry")
        if registry is not None and not self._tool_registered:
            from typing import cast

            registry.register_tool(
                cu_tool.TOOL_NAME, cast("Any", cu_tool.DEFINITION), cu_tool.execute
            )
            self._tool_registry = registry
            self._tool_registered = True
        return ctx

    # ── 图进上下文 ──────────────────────────────────────────────

    async def _on_before_llm_call(self, ctx: HookContext, **kwargs: Any) -> HookContext:
        base: list[dict[str, Any]] | None = ctx.data.get("modified_messages")
        if base is None:
            base = ctx.data.get("messages")
        if not base:
            return ctx

        # 找出所有「带截图痕迹」的消息位置（标记或已转好的 image parts）
        idxs: list[int] = []
        for i, m in enumerate(base):
            c = m.get("content")
            if _has_image(c) or (isinstance(c, str) and MARKER_RE.search(c)):
                idxs.append(i)
        if not idxs:
            return ctx

        keep = set(idxs[-KEEP:])
        out: list[dict[str, Any]] | None = None

        for i in idxs:
            m = base[i]
            c = m.get("content")
            if i in keep:
                if isinstance(c, str):
                    mm = MARKER_RE.search(c)
                    assert mm is not None
                    path, w, h = mm.group(1), mm.group(2), mm.group(3)
                    b64 = _b64(path)
                    if b64 is None:
                        newc: Any = MARKER_RE.sub(
                            f"（截图 {w}x{h} 已过期不可读：{path} 不存在，请重新 screenshot）", c
                        )
                    else:
                        newc = [
                            {
                                "type": "text",
                                "text": MARKER_RE.sub(
                                    f"（截图 {w}x{h} 已附在本条消息的图片 part 里）", c
                                ),
                            },
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                            },
                        ]
                        self._converted += 1
                else:
                    continue  # 已是 parts，保持
            else:
                # 旧图 → 退回纯文本（省掉 base64 与 image token）
                txt = _content_text(c)
                txt = MARKER_RE.sub("", txt).rstrip()
                if "已从上下文移除" not in txt:
                    txt += "\n（该截图已从上下文移除以省 token；需要再看请重新 screenshot）"
                newc = txt

            if newc == c:
                continue
            if out is None:
                out = list(base)
            nm = dict(m)
            nm["content"] = newc
            out[i] = nm

        if out is not None:
            ctx.data["modified_messages"] = out
        return ctx
