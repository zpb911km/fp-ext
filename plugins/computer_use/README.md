# computer_use — 让 FP 自己看屏幕、动鼠标键盘

一个插件包，两件事：

1. **工具** `computer_use(action=...)` —— 单工具 + action 枚举，对齐 Anthropic computer-use
   全套 17 个动作（screenshot / zoom / wait / mouse_move / 五种 click / drag / down / up /
   scroll / type / key / hold_key / cursor_position）。
2. **图进上下文** —— 工具结果只是「文本 + 一行标记 `[cuimg:<jpg路径> WxH]`」；
   `ON_BEFORE_LLM_CALL` 钩子把带标记的那条 tool 消息换成 content parts
   （`text` + `image_url` data-uri），模型这才能**看到**截图。

> 为什么不在 `execute` 里直接返回 parts：`io.tool_result(result)` → WebSocket 事件、
> `result[:5000]`、会话落盘都假定是 str。返回 str + 钩子改写 = 只动 LLM 侧的请求面，
> 展示层 / 前端零影响。

版本 0.1.0 · GPL-3.0 · author zpb · 仓库 github.com/zpb911km/fp-ext（`plugins/computer_use`）

**安装**（别人用）：

```bash
fp ext fetch https://github.com/zpb911km/fp-ext      # 拉到暂存区，列全部资产
fp ext review <name> --approve                        # 审查（安全规则，人工/AI 读一遍）
fp ext install plugins/computer_use                   # 落地到 fetched/
# 然后 reload（两段式）让 ON_INIT 注册工具
```

直接 clone 到 `~/.local/share/fp/public/` 也行（public 优先级高于 fetched）。
装完自检：`fp ext list | grep computer_use` → 新会话里 `computer_use(action="screenshot")` 应返回一张图。

---

## 1. 文件

| 文件 | 角色 |
|---|---|
| `__init__.py` | `__fp__` manifest + 导出 `ComputerUsePlugin` |
| `plugin.py` | 生命周期：`ON_INIT`(priority 70) 注册工具；`ON_BEFORE_LLM_CALL`(priority 90) 转图 |
| `tool.py` | `DEFINITION`（schema + 描述）+ `execute`（17 个 action 的分派）+ 视图坐标换算 |
| `cu_core.py` | 内核：uinput 绝对指针 / 键盘、spectacle 截图、PIL 缩放裁切、kwin cursorPos |

## 1.5 用法：一个工具，17 个 action

```python
computer_use(action="screenshot")                                  # → 回一张图 + 尺寸
computer_use(action="left_click", coordinate=[400, 536])            # 坐标 = 上一张图的像素
computer_use(action="type", text="hello")                           # ASCII；中文走剪贴板(见坑#8)
computer_use(action="key", text="ctrl+s")
computer_use(action="zoom", region=[1000, 820, 1568, 937])          # 放大子图，之后坐标按它算
```

| action | 参数 | 说明 |
|---|---|---|
| `screenshot` | — | 截全屏 |
| `zoom` | `region=[x0,y0,x1,y1]` | 对上次截图局部放大（之后坐标换成放大图坐标） |
| `wait` | `duration` | 等待后截图 |
| `mouse_move` | `coordinate` | 只移不点 |
| `left_click` / `right_click` / `middle_click` | `coordinate?` | 不带坐标 = 原地点击 |
| `double_click` / `triple_click` | `coordinate?` | 连点 |
| `left_click_drag` | `start_coordinate` + `coordinate` | 按住拖 |
| `left_mouse_down` / `left_mouse_up` | — | 分步按下/松开 |
| `scroll` | `scroll_direction`, `scroll_amount`, `coordinate?` | up/down/left/right |
| `type` | `text` | 仅 ASCII（中文请用剪贴板） |
| `key` | `text` | 组合键，如 `ctrl+s` / `alt+Tab` / `Return` |
| `hold_key` | `text`, `duration` | 按住不放 |
| `cursor_position` | — | 回 `(x,y)`（慢 ~0.8s，不截图） |

除 `cursor_position` 外**每个动作都带一张图回来**（`screenshot`/`zoom` 本身就是截；其它动作执行完自动补截一张全屏）。
回执文本里带 `[cuimg:…]` 标记，钩子把它变成 image part。

## 2. 依赖与前提（换机器必查）

- **KDE Plasma / Wayland (kwin)** —— 实测环境；`gnome`/`sway` 未测。
- **可写 `/dev/uinput`** —— 本机 zpb 在 `input` 组 + ACL 已给。没有就 `chmod`/udev 规则。
- 可执行：`spectacle`（`-b -n -f -o` 全屏截图）、`qdbus6`、`journalctl --user`
- Python 包：`Pillow`
- **LLM 端点支持 `image_url` content parts** —— 本机实测 `silicon-flow / deepseek-ai/DeepSeek-V4.1-Flash`
  （user 与 tool 消息都收 parts）。端点不认 parts 时图会被拒或忽略，整个插件白转。
- 环境变量（`cu_core.ENV` 里硬编码，换用户要改）：
  `XDG_RUNTIME_DIR=/run/user/1000` `WAYLAND_DISPLAY=wayland-0`
  `DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus`

**硬编码的屏幕常量**（本机双屏；换屏必须重测后改）：

```
LAYOUT_W, LAYOUT_H = 2571, 1536   # 逻辑布局包围盒（kwin cursorPos 空间）
SHOT_W, SHOT_H     = 5142, 3072   # spectacle 截图 = 逻辑 × 2
ABS_MAX            = 32767        # uinput ABS_X/ABS_Y 量程
SEND_W             = 1568         # 发给模型的图宽（Anthropic 长边上限）
SEND_H             = 937
```

## 3. 链路

```
model 调 computer_use(action)
  → tool.py 把「视图坐标」→ 逻辑坐标
  → cu_core：uinput 虚拟设备（/dev/uinput → libinput → kwin）
  → spectacle 全屏 PNG 5142×3072
  → to_send(): PIL 缩到 1568×937 JPEG(q82)（zoom 时先裁再放大）
  → execute 返回 str: "header … cursor=(x,y)\n截图 WxH…\n[cuimg:/tmp/fp_cu/shots/send_*.jpg WxH]"
  → plugin._on_before_llm_call: 只把**最近 KEEP=1 张**标记改成 [text, image_url]
     更早的图退回纯文本占位（并写明「已从上下文移除」）
  → 模型看到图 → 下一轮给坐标
```

## 4. 坐标三层（实测对齐）

| 层 | 数值 | 谁在用 |
|---|---|---|
| 逻辑层 | 2571×1536（左屏 2560×1440@1.5 → 1707×960；右屏 1920×1080@1.25 旋转 → 864×1536） | kwin cursorPos、uinput ABS 映射 |
| 截图层 | 5142×3072 = 逻辑 × 2 | spectacle 输出、PIL 裁切 |
| 发送层 | 1568×937 | **模型看到的图**，模型给的坐标就是这层像素 |

换算：`logical = coord * LAYOUT_W / SEND_W`（等比）。

**视图变换 `_VIEW`**：`zoom` 返回的是放大后的子图，自成一套坐标。
- zoom 时记录 `(x0, y0, k)`；之后任何返回**全屏图**的动作把 `_VIEW` 重置为 `(0,0,1)`。
- `_view_to_send` / `_send_to_view` 负责两个方向；回执里的 `cursor=(x,y)` 也走它。

**黑区**：双屏非矩形布局 → 截图有黑色无覆盖区，坐标落那里指针会被夹到屏幕边缘。
已写进工具描述提醒模型。

**光标读回**：`kwin scripting loadScript + journalctl --user` 抓 `print("CURPOS", x, y)`。
慢（~0.8s），但只有 `cursor_position` 和回执的 cursor= 用。

## 5. 实测踩过的坑（别再踩）

| # | 坑 | 真相 / 解法 |
|---|---|---|
| 1 | `xdotool` 移指针 kwin 看不见 | 只动 Xwayland 的 X 指针；**全局 Wayland 指针不动**（实测 cursorPos 不变） |
| 2 | `xdg-desktop-portal.RemoteDesktop` | 接口齐（v2，键盘/指针/触摸全有），但每次 `Start` 要用户在屏幕上过授权框 → 放弃 |
| 3 | uinput 建虚拟鼠标 | 直接造绝对指针 `ABS_X/ABS_Y`（0..32767 线性映射布局包围盒），免授权免 root |
| 4 | **evdev 键码不是顺序的** | 字母 `qwertyuiop`=16..25、`asdfghjkl`=30..38、`zxcvbnm`=44..50；数字 `1..0`=2..11 → 查表 CHARMAP |
| 5 | 滚轮 evdev 码写反过 | 纵向 `REL_WHEEL=8`(+HI_RES=11)；横向 `REL_HWHEEL=6`(+HI_RES=12)。`down/right`=负值 |
| 6 | **zoom 后坐标空间错位** | zoom 图是子图，按 1568×937 折算必偏 → 加 `_VIEW` 变换（见 §4） |
| 7 | `type` 打 ASCII 出汉字 | 本机中文输入法激活时 ASCII 被它转汉字 → 先 `key "Shift"` 切英文 |
| 8 | 中文打不出来 | `type` 只走 US 布局 evdev；中文/非 ASCII 走**剪贴板**：`xclip` 写 Xwayland 剪贴板（`DISPLAY=:1`）→ `key ctrl+v` |
| 9 | 截图 base64 被写回会话 | `modified_messages` 会**写回 `_conv`（永久）**；一张 1568 宽 JPEG ≈ 130KB base64 / ~950 token，每轮重发 → **只留 KEEP=1 张真图**，旧图退文本 |
| 10 | 为什么不在 execute 返回 parts | `io.tool_result` / WS 事件 / `result[:5000]` / 落盘都假定 str |
| 11 | 钩子优先级 | `ON_BEFORE_LLM_CALL` 用 priority 90（排在 `ctx_trim_hint` 的 100 **之前**）：先转图，再让它按长度裁 |

## 6. 已知限制 / 没独立验过的

- `middle_click` / `double_click` / `triple_click` / `left_mouse_down+up` —— 代码路径与已验证的
  `left_click` 同源（同按钮码，仅次数/分步不同），**没有单独点过**。
- `type` 只支持 US 布局 ASCII；非 ASCII 会被跳过并在回执里标出。
- 屏幕常量硬编码（§2）→ 换屏要重测后再改。
- `cursor_position` ~0.8s（kwin journalctl 抓 print）。
- 截图落 `/tmp/fp_cu/shots/`，**不清理**（重启清 /tmp 就没了）。
- 单屏 / 其它 DE / 非 KDE 未测。

## 7. 端到端验证记录（2026-12-26，本机实测）

真桌面、真窗口上跑过：`screenshot` → `zoom` → 按 zoom 图坐标 `left_click` 命中输入框 →
`type`（发现 IME 坑）→ `key` shift / ctrl+a / Backspace → `scroll down` →
`left_click_drag` → `hold_key` → `cursor_position`；以及一次完整 E2E：
用 mouse/key + 剪贴板粘贴把「测试成功,立刻停止」敲进 Edge 里的 FP WebUI 输入框并回车发送 →
消息以用户消息回到本会话。

回归验证：子进程隔离测试（扫描到插件 → 注册 `computer_use` → 17 action → 真跑
`cursor_position` → 钩子把标记改写成 parts）→ 两段式 reload → 新实例里工具可用。

## 8. 来历

为什么做：FP 的 LLM 端点（DeepSeek-V4.1-Flash @ silicon-flow）本身已支持 `image_url`
content parts，但 FP 管道里所有 content 都是 `str`，图进不了模型上下文 —— 也就是
**模型能看，框架没接**。插件补的就是这一段：工具返回 str+标记 + `ON_BEFORE_LLM_CALL`
钩子把标记换成 parts，不去改核心的类型假设。

同类做法参照：Anthropic computer use（截图放 tool_result 的 image block，坐标=截图像素）、
UI-TARS（文本动作 `click(start_box='(x,y)')`）、Set-of-Mark（画编号框让模型选编号）。

发布：`~/.local/share/fp/public`（git remote `git@github.com:zpb911km/fp-ext.git`）。
`fp ext share --push` = 校验（清单/`__fp__`/孤儿/静态扫描）+ commit + push。
