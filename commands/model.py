"""model 命令 — 用户覆盖位（**纯转发壳**）

切换模型是**内核功能**：实现已下沉到 ``fp_core.core.model_ops.switch_model``
（换芯 + 落盘 + 同步内存态 + 广播 ``model_changed``），公开入口是
``portal.run.set_model(kid)``；命令层只剩「人话解析 + 文本排版」，那是内置
``fp_core.commands.model``。

本文件（public 覆盖位）此前是**唯一实现**：自己 import 内核私有模块、直接改
``svc._client`` / ``svc._config`` / ``agent.client``、自己 _atomic_write 写配置，
并且拿 state 类型标注当入口 —— 于是任何别的壳（ACP、webui addon）想换模型只能
``portal.run.command("/model <kid>")`` 拼人话。现已回收：本文件只转发内置实现。
"""

__fp__ = {
    "name": "model",
    "version": "2.0.0",
    "description": "/model 查看/切换 LLM 供应商·模型（转发内置实现，切换走内核 model_ops）",
    "author": "zpb",
    "license": "GPL-3.0",
    "type": "commands",
}

from fp_core.commands import model as _base

name = _base.name
aliases = list(_base.aliases)
description = _base.description
execute = _base.execute
