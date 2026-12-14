"""
Ask LLM —— 向网页版 AI 提问（无状态单轮）
================================================

三个工具的分工（provider 层已统一在 public/plugins/webai/lib/，差别只在工具语义）：
    ask_llm  = provider.search()  无状态单轮，**总是联网检索**，返回答案 + 引用来源
    copilot  = provider.ask()     有状态多轮，同一会话记得上下文（探讨 / 评审 / 结对）
    （vision 已取消：它的"单轮 + 看图"被本工具的 files 覆盖）

**附件**：`files` 让本工具带文件提问 —— 底层仍是 `search()`（= `ask(search=True)`），
只是多挂一个 `files`。按类型分诊能力门（_files.required_caps）：
    图片 → search + vision（glm / qwen / stepfun）
    其它 → search + attach（能收附件的后端）
    混合 → 四者都要
不满足会明确报错并列出对应可用的后端（**绝不静默丢文件** —— 静默丢文件会让
模型拿不到却照答不误，是最难排查的一类故障）。
`image_paths` 是旧参数名（v1.2.0），仍接受，等价于 `files`。

多后端：真正的调用细节（端点 / 鉴权 / 搜索解析 / 上传）在 public/plugins/webai/lib/。
本插件只做：能力选择 + 参数校验 + 结果格式化。

provider 可选（取决于 webai 里注册了哪些）：
    qwen      结构化引用来自 web_search phase
    deepseek  结构化引用来自 response/search_results
两者都会返回 {url, title, snippet} 形态的引用，故输出格式统一。
"""

import asyncio
import importlib.util
import os
import sys
from typing import Any


from .. import lib as _webai
from . import _files

TOOL_NAME = "ask_llm"
def _search_providers() -> list:
    """只列出声明了 search 能力的后端"""
    if not _webai:
        return ["qwen"]
    out = []
    for n in _webai.names():
        try:
            if "search" in getattr(_webai.get(n), "capabilities", set()):
                out.append(n)
        except Exception:  # noqa: BLE001
            continue
    return out or ["qwen"]


def _err(msg: str) -> dict:
    return {"answer": "", "references": [], "queries": [],
            "raw_content": "", "success": False, "error": msg}


def _available_models(name: str) -> list:
    """列出某 provider 的可用模型 id。探测失败返回 []（不硬编名字）。"""
    try:
        ms = _webai.models(name) or []
    except Exception:  # noqa: BLE001
        return []
    out = []
    for m in ms:
        mid = (m.get("id") or m.get("name")) if isinstance(m, dict) else m
        if mid:
            out.append(str(mid))
    return out


def _friendly_error(name: str, exc: Any, model: str = "") -> str:
    """把裸露异常归类成可操作的提示（webai.classify + core.retry_hint）。"""
    kind = _webai.classify(name, exc)
    EK = _webai.core.ErrorKind

    if kind == EK.AUTH:
        # 凭据失效 → 阻塞自愈已在 provider 层试过且失败 —— 直接说不可用，
        # 不指引自愈（自愈都试过了，再给命令是噪音）。
        return f"{name} 不可用（凭据失效，自动恢复失败：{exc}）"

    if kind == EK.QUOTA:
        # 额度/频率用完 → 直说，别让调用方白重试
        return f"{name} 额度/频率已用完，请勿重试，换一家 provider（{exc}）"

    if kind == EK.UNSUPPORTED:
        msg = f"{name} 不支持该请求"
        if model:
            msg += f"（模型「{model}」不可用）"
            avail = _available_models(name)
            if avail:  # models() 返回空就不列，别硬编
                shown = ", ".join(avail[:20])
                if len(avail) > 20:
                    shown += f" …(共 {len(avail)} 个)"
                msg += f"；可用模型: {shown}"
        return f"{msg}（{exc}）"

    # TRANSIENT / CONTENT_POLICY / UNKNOWN → 给通用动作建议
    return f"{name} 调用失败（{kind.value}）：{exc}；建议：{_webai.core.retry_hint(kind)}"


def ask_llm(keywords: str, provider: str = "", think: bool = False,
            model: str = "", files: Any = None, image_paths: Any = None) -> dict:
    """单轮联网提问；`files` 非空时带附件提问（图片理解 / 图表问答 / 文档数据问答）。

    `image_paths` 是旧名（v1.2.0），仍接受，等价于 `files`。

    provider 留空则按 webai 的优先级**轮询**自动挑（mimo → deepseek → glm →
    stepfun → qwen，首次按此序，之后每次顺延下一家），跳过凭据未就绪的后端，
    避免压力连续集中同一家。带附件时轮换只在声明了对应能力的后端里进行
    （图片→vision，其它文件→attach，混传→取覆盖更窄的能力当代表；选中后
    仍按全量所需能力复核，不会静默放行）。留空时某家凭据失效会先尝试
    **阻塞自愈**，失败则顺手预热并轮询下一家，全部失败才汇总各家原因报错；
    显式指定 provider 时自愈失败直接报不可用（不指引自愈）。
    model 留空则用 provider 默认模型；不合法/不可用时会附上该家可用模型清单。
    返回 {answer, references, queries, raw_content, success, error}
    """
    if not _webai:
        return _err("webai 包缺失：<数据目录>/public/plugins/webai/lib/")

    if files is None:
        files = image_paths                      # 旧名兼容
    paths, perr = _files.check_paths(files) if files else ([], "")
    if perr:
        return _err(perr)
    need = _files.required_caps(paths) if paths else set()
    # 轮换只收单个能力，故取**覆盖后端最少**的那个当代表（先缩候选再由全量 need
    # 复核 —— 不会挑到"只满足一半"的后端白跑一趟）。stepfun 收文件后 vision/attach
    # 覆盖数相同，key 加字母序做 tiebreak（attach < vision），否则 min 随集合遍历
    # 序抖动，混传的代表能力会跨进程不确定。
    rot = min(need, key=lambda c: (len(_files.capable(c)), c)) if need else "search"

    def _is_auth(exc: Any, prov: str) -> bool:
        try:
            return _webai.classify(prov, exc) == _webai.core.ErrorKind.AUTH
        except Exception:  # noqa: BLE001
            return False

    def _try_one(cand: str, auto: bool):
        """试一家 → ("ok", 结果) / ("auth", None) / ("skip", 原因) / ("err", 文案)。

        * auth   = 服务端拒了本地凭据 —— 显式 provider 时**阻塞自愈已试过**
                   （_wrap_heal），到这里就是没修好；auto 时预热 + 轮询下家。
        * skip   = 本地凭据未就绪等**前置**不可用 —— auto 模式跳过换下家，
                   显式 provider 则是硬错误。
        """
        try:
            p = _webai.get(cand)
        except Exception as e:  # noqa: BLE001
            return ("err", f"未知 provider「{cand}」：{e}")
        caps = getattr(p, "capabilities", set())
        if "search" not in caps:
            return ("err", f"provider「{cand}」不支持 search 能力")
        missing = need - caps
        if missing:
            # 明说谁能干这事，而不是让调用方去猜（措辞统一在 _files.cap_error）
            return ("err", _files.cap_error(cand, missing))
        ok, why = p.available()
        if not ok:
            return ("skip", why) if auto else ("err", why)
        refs = None
        if paths:
            refs, uerr = _files.upload_files(cand, paths)
            if uerr:
                return ("err", uerr)
            refs = refs or None
        try:
            r = p.search(keywords, think=think, model=model, files=refs)
        except Exception as e:  # noqa: BLE001
            if _is_auth(e, cand):
                return ("auth", None)
            return ("err", _friendly_error(cand, e, model))
        answer = (r.get("text") or "").strip()
        if not answer:
            return ("err", "回答为空（可能被限流、内容审核，或该后端未返回正文）")
        return ("ok", {
            "answer": answer,
            "references": r.get("references") or [],
            "queries": r.get("queries") or [],
            "raw_content": answer,
            "success": True,
            "error": "",
            "provider": cand,
        })

    name = (provider or "").strip().lower()
    if name in ("", "auto"):
        # auto：逐家尝试。AUTH → 阻塞自愈（_wrap_heal 内）失败后**顺手预热**这家
        # （下次轮回来时已就绪）再试下家；非 AUTH 硬失败（如 QUOTA）直接报；
        # 全挂才把各家原因汇总给调用方 —— 不指引自愈。
        tried: list = []
        for cand in _webai.rotation_order(rot):
            status, payload = _try_one(cand, auto=True)
            if status == "ok":
                _webai.note_success(cand)
                return payload
            if status == "auth":
                _webai.prewarm(cand)
                tried.append(f"{cand}:凭据失效（已触发后台自愈）")
                continue
            if status == "skip":
                tried.append(f"{cand}:{payload}")
                continue
            return _err(payload)
        what = {"search": "联网", "vision": "带图", "attach": "带文件"}[rot]
        return _err(f"没有可用的{what}后端 —— " + "；".join(tried))

    status, payload = _try_one(name, auto=False)
    if status == "ok":
        return payload
    if status == "auth":
        # 显式 provider：阻塞自愈已试过且失败 —— 直接说不可用，不指引自愈。
        return _err(f"{name} 不可用（凭据失效，自动恢复失败）")
    return _err(payload)


# ── 插件定义 ────────────────────────────────────────────────────

DEFINITION = {
    "type": "function",
    "function": {
        "name": "ask_llm",
        "description": (
            "向另一个厂商的网页版大模型提问（无状态单轮，多后端）——"
            "它不是搜索引擎，是让那家模型自己联网检索后作答。"
            "参数即能力：provider 选厂商（换一家=换脑子，同一问题可换着问做交叉验证）、"
            "think 开深度思考、model 指定型号、"
            "files 带文件让它看（截图 / 图表 / 照片 / 文档 / 数据文件；"
            "图片理解实测为真正的图像理解，不只是 OCR，"
            "非图片文件是否支持取决于后端，不支持会明确报错）。"
            "返回答案 + 结构化引用来源；适合要出处的实时性问题、多厂商对比、让另一家模型读图/读文档。"
            "不保留上下文：每次调用都是一次全新对话。"
            "边界：要多轮探讨 / 让它记住上下文 → copilot。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "keywords": {
                    "type": "string",
                    "description": "要问它的问题（本工具总是联网检索，写成问题陈述比写成指令更有效）",
                },
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "可选：要一并理解的文件路径（绝对路径，如 /tmp/screenshot.png 或 /tmp/data.csv）。"
                        "多张就传多个元素，单张也用数组（最多 6 个）。"
                        "图片自动在支持看图的后端（glm/qwen/stepfun）之间轮换；"
                        "其它文件只在能收附件的后端里轮换；deepseek/mimo 不收附件，指定它们会明确报错。"
                    ),
                },
                "provider": {
                    "type": "string",
                    "enum": _search_providers(),
                    "description": "用哪个后端，留空=自动（优先后端不可用时自动换）。不同厂商检索覆盖不同，可换着问。",
                },
                "think": {
                    "type": "boolean",
                    "description": "深度思考模式，更慢但更准，默认 false",
                },
                "model": {
                    "type": "string",
                    "description": "指定模型（留空=用 provider 默认）。不同厂商可用模型不同，传了不可用的模型会返回该家可用清单。",
                },
            },
            "required": ["keywords"],
        },
    },
}


# ── 执行器 ──────────────────────────────────────────────────────

async def execute(params: dict[str, Any]) -> str:
    keywords = (params.get("keywords") or "").strip()
    if not keywords:
        return "错误：需要 keywords 参数"

    provider = (params.get("provider") or "").strip()
    think = bool(params.get("think", False))
    model = (params.get("model") or "").strip()
    # "files" 为主名，"image_paths" 是旧名（v1.2.0），兼容接收
    files = params.get("files") or params.get("image_paths")

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None, lambda: ask_llm(keywords, provider, think, model, files=files))

    if not result.get("success"):
        return f"ask_llm 调用失败: {result.get('error', '未知错误')}"

    answer = result.get("answer", "")
    references = result.get("references", [])
    queries = result.get("queries", [])
    used = result.get("provider", provider)

    lines = []
    head = f"🤖 ask_llm [{used or '自动'}]"
    if queries:
        head += f"（查询: {' | '.join(queries)}）"
    lines.append(head + ":\n")
    lines.append(answer)

    if references:
        lines.append(f"\n\n📎 引用来源 ({len(references)} 条):")
        for i, ref in enumerate(references[:10], 1):
            lines.append(f"\n{i}. {ref.get('title', '')}")
            lines.append(f"   {ref.get('url', '')}")
    return "\n".join(lines)
