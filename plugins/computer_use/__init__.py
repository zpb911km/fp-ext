"""computer_use 插件 — Anthropic computer-use 工具组（截图→看→uinput 注入）"""

__fp__ = {
    "schema": 1,
    "name": "computer_use",
    "type": "plugins",
    "version": "0.1.0",
    "description": "控制本机桌面（Linux Wayland）：单工具 computer_use(action=...) 对齐 Anthropic computer-use 全套动作，截图经钩子以 image part 送进模型上下文",
    "author": "zpb",
    "license": "GPL-3.0",
}

from .plugin import ComputerUsePlugin

__all__ = ["ComputerUsePlugin"]
