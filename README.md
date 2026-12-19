# MToolLocal

> **⚠️ AI 产物声明**：本项目的代码、文档、图标与默认提示词均由 AI 生成，人工仅提出需求、实际测试并反馈问题。项目未经专业代码审计，可能存在缺陷与风险，请自行审阅代码、自行承担使用风险。
>
> **⚠️ Unity 部分未经验证**：Unity 支持目前**只有 BepInEx 插件源码**，作者**从未编译、也从未在实际 Unity 游戏中测试过**，是否可用、如何适配都**不清楚**。实际验证过的只有 **Ren'Py** 流程（静态扫描 → 补丁写入 → 游戏内切换）。

一个本地游戏翻译工具：对 Ren'Py 游戏**静态扫描文本 → 批量翻译 → 写入 `game/tl` 补丁**，补丁写完后游戏可完全离线游玩，并支持游戏内按快捷键在中文补丁与原语言之间一键切换。翻译可接本地 **LM Studio / OpenAI 兼容接口**，也可直接使用**谷歌 / 微软免费接口**（浏览器同款通道，无需申请 API Key）。

![翻译补丁页](docs/screenshot-translate.png)

![翻译设置页](docs/screenshot-settings.png)

## 下载（Windows EXE）

- 到 [Releases](../../releases/latest) 下载 `MToolLocal.exe`：单文件、约 12 MB、Windows 10/11 x64，**无需安装 Python**。
- 双击运行打开桌面窗口（不启动浏览器、无控制台窗口）。运行时在 EXE 同目录创建 `data\`（`config.json` + 译文缓存 `translations.db`）；目录不可写时改用 `%LOCALAPPDATA%\MToolLocal\data`。
- EXE 未做代码签名，首次运行可能被 SmartScreen 提示，点「更多信息 → 仍要运行」即可；也可直接从源码运行。
- 同一时间只允许一个实例：重复双击不会多开窗口，只会把已打开窗口切回前台。

## 这个工具能做什么

- **Ren'Py 文本扫描**：提取对白、`_()` 字符串、菜单选项、界面文本、`Character` 角色名，以及 `renpy.notify("...")` 通知/提示文本（含 `%s` 格式模板，如「所有属性提升了 %s！」）；带 `.rpy` 关键字黑名单和全局按原文去重，避免把 `scrollbars "vertical"` 之类代码当文本。可选同时静态扫描编译态 `.rpyc`（无需运行游戏）。
- **三种翻译接口**：本地 LM Studio / OpenAI 兼容接口（支持自定义提示词、术语表、控制符校验重试）；谷歌免费接口；微软免费接口（后两者无需申请 Key，见下文）。
- **批量翻译**：多线程并发、实时进度条（百分比 / 已处理 / 缓存 / 失败 / 用时）、停止按钮、SQLite 译文缓存（按接口隔离，重翻优先命中缓存）。
- **控制符保护**：`[player_name]`、`{i}`、`{color=#...}`、`\n`、`%s` 等标记会逐条校验；整句被翻坏时只翻普通片段再按原位拼回；纯占位符文本（`[name]` 等）原样保留、不送翻译。LM Studio 重试时把上一版坏译文作为 assistant 历史、纠错要求放在原始文本之后，并检测「把纠错提示词/系统提示词当译文返回」的异常输出（如「你的先前翻译修改或遗漏了控制令牌…」），直接丢弃重试，不会写入补丁或污染缓存；旧版本已缓存/已写入的此类坏译文会被校验自动识别并忽略、重新翻译。
- **写入 Ren'Py 补丁**：生成 `game/tl/<lang>/strings.rpy`（标准 `translate <lang> strings:` 块）、字体映射 `fonts.rpy`、可选自动把界面文本/角色名包上 `_()`（写前自动备份原 `.rpy`，幂等），并复制系统微软雅黑到游戏目录。
- **字号可调**：对白字号（默认 28，可叠加偏移）、对话选择框字号（默认 28）独立可调；**角色名保持游戏原始字号，不改动**。
- **游戏内一键切换语言**：按 F8（可改）在中文补丁和原语言间即时切换，`persistent` 记忆，完全离线，逻辑写在 `game/mtool_local_lang.rpy`，删掉即还原。
- **原生桌面 GUI**：Tkinter 窗口，6 个标签页（翻译补丁 / 翻译设置 / Unity 实时桥接 / 术语表 / 翻译提示词 / 运行日志），后台线程执行耗时操作不卡界面；译文可双击直接编辑。
- **可选旧版网页控制台 / 本地 HTTP 桥接**：`127.0.0.1:8765` 提供 API，供旧版网页界面和（未验证的）Unity 插件调用。

## 不能做什么 / 已知限制

- **只支持 Ren'Py 6/7/8 常见结构与 Unity（未测试）**，不支持 MTool 的 19 种引擎；不处理加密脚本、图片文字、自定义渲染管线、`.rpa` 归档（需先自行解包）。
- 静态扫描靠规则过滤，不保证 100% 准确；译文写入前请用游戏实际跑一遍，保留自动备份。
- 免费接口是非官方公共通道，可能限流、需要代理或被上游关停；且不支持提示词和术语表。
- **Unity 插件仅提供 C# 源码，未编译、未运行、未测试，具体如何适配完全不清楚**，详见 [`unity_plugin/README.md`](unity_plugin/README.md)。
- 详见下文「限制与注意」。

## 目录结构

- `MToolLocal.exe`（Releases 产物）— 桌面 EXE；源码里不含，由 `build_exe.bat` 生成到 `dist/`
- `start.bat` — 源码方式启动桌面 GUI（无控制台窗口）
- `start_web.bat` — 备用：启动旧版网页控制台（http://127.0.0.1:8765）
- `gui.py` — Tkinter 原生桌面控制台（直接调用 core，不依赖浏览器）
- `app.py` — 零依赖 HTTP 服务与 API 路由（旧版网页 / Unity 桥接共用）
- `core/` — 配置、SQLite 缓存、LM Studio 客户端、免费接口（谷歌/微软）、翻译队列、Ren'Py 适配器
- `web/` — 旧版网页控制台页面
- `unity_plugin/` — BepInEx 插件源码与工程文件（**未测试**）
- `docs/` — README 用的演示截图
- `build_exe.bat`、`icon.ico` — 打包脚本与应用图标
- `data/` — 运行时生成 `config.json` 和 `translations.db`（已 `.gitignore`）

## 从源码运行 / 自行打包 EXE

源码只用 Python 标准库（tkinter 随 Python 自带），无需安装任何运行依赖。

```bat
:: 需要自带 tkinter 的 Python 3.12（64 位）
python gui.py
:: 或双击 start.bat
```

打包单文件 EXE（需要 PyInstaller，`pip install pyinstaller`）：

```bat
build_exe.bat
:: 产物: dist\MToolLocal.exe
```

## 快速开始（源码版 / EXE 版相同）

1. 默认使用本机 LM Studio：启动 LM Studio，加载模型，打开本地服务器（默认 `http://127.0.0.1:1234/v1`）。不想开 LM Studio 可在「翻译设置 → 翻译接口」改选**谷歌 / 微软免费接口**（无需申请 API Key，联网即用，详见下一节）。
2. 启动程序：EXE 双击即可；源码方式双击 `start.bat`。
3. 在「翻译设置」页确认「翻译接口」：LM Studio 填地址和模型名；谷歌/微软免费接口只需联网（谷歌需代理时填「网络代理」）。点「保存配置」或「测试连接」（会实际试翻一句 Hello 验证通道）。
   - 没开 LM Studio 或没网也可以勾选「模拟模式」验证整条链路。
4. 顶部「游戏根目录」填/浏览游戏目录，选引擎，点「识别引擎」。
5. Ren'Py：到「翻译补丁」页点「扫描脚本中的文本」→ 勾选 →「批量翻译选中文本」→「写入 game/tl 补丁」。扫描结果按类型分组：对白、`_()` 字符串、菜单选项、界面文本、角色名。
6. 中文字体**默认固定为系统微软雅黑**（`C:\Windows\Fonts\msyh.ttc`）且默认对白字号 28，无需每次设置；写入时会自动复制字体到游戏目录并生成字体映射。
7. Unity（**未测试，仅供参考**）：需自行编译 `unity_plugin` 并放置 BepInEx 插件，再启动游戏；捕获队列会在「Unity 实时桥接」页显示。

## 翻译接口：LM Studio / 谷歌免费 / 微软免费

「翻译设置」页顶部的「翻译接口」三选一：

| 选项 | 是否需要 Key | 说明 |
|---|---|---|
| LM Studio / OpenAI 兼容（本地大模型） | 不需要（本机） | 默认。支持自定义提示词、术语表、控制符校验重试；需要加载模型并开启本地服务（默认 `http://127.0.0.1:1234/v1`）。 |
| 谷歌翻译（免费接口） | **无需申请** | 非官方网页端点 `translate.googleapis.com/translate_a/single?client=gtx`（不属于谷歌 Cloud Translation 付费 API）。无需 Key；可能限流；**中国大陆一般无法直连**，需在「网络代理」填代理，或依赖已开启的 Windows 系统代理。 |
| 微软翻译（免费接口） | **无需申请** | 微软 Edge 浏览器翻译的免鉴权端点 `edge.microsoft.com/translate/translatetext`（旧的 `edge.microsoft.com/translate/auth` 令牌接口已被微软关停）。无需 Key；一般国内可直接连接；可能限流或接口变更。 |

- 官方 API（Google Cloud Translation、Azure AI Translator）才需要申请 Key + 开通计费；本工具用的是浏览器同款免费网页通道，**不用申请**。免费通道属非官方接口，随时可能限流或失效，失败时换接口/降低并发/填代理即可。
- 免费接口是机器翻译：不使用「翻译提示词」和「术语表」；`[变量]`/`{标签}`/`\n`/`%s` 控制符会自动保护（整句校验失败时改为只翻普通片段再按原位拼回），译文仍会做控制符校验，翻坏的直接丢弃不写入补丁；纯占位符/纯符号文本原样保留、不请求接口。
- **网络代理**（可选）：如 `http://127.0.0.1:7890` 或 `socks5://127.0.0.1:10808`，支持账号密码；留空 = 跟随 Windows 系统代理（读取 Internet 选项并自动探测端口是 HTTP 还是 SOCKS5，适配 v2rayN 等系统代理）。免费接口最多自动重试 5 次（退避期间可点停止）。
- 缓存按接口分命名空间：切换接口不会误用另一种接口的旧译文；LM Studio 原有缓存保持命中。

## 桌面 GUI（默认）

`gui.py` 用标准库 Tkinter 写原生窗口，翻译、扫描、写入都直接调用 core，**不常驻浏览器进程**；窗口只在主线程刷新界面，耗时的扫描/翻译/写入/连接测试都在后台线程执行（通过线程安全队列回传结果，不会卡界面）。

| 标签页 | 功能 |
|---|---|
| 翻译补丁 | 扫描脚本文本、实时进度条（百分比/已处理/缓存/失败/用时）、**停止翻译**、写入补丁；5 列表格（选择/类型/位置/原文/译文），点击「选择」列切换勾选，**双击译文单元格或按 F2 可直接编辑译文**；角色名(不翻译) 行置灰；含 .rpyc 开关与补丁语言设置 |
| 翻译设置 | 翻译接口三选一（LM Studio / 谷歌免费 / 微软免费，含说明与测试连接）、LM Studio 地址/模型、源/目标语言、温度、并发、网络代理（支持 http:// 与 socks5://）；Ren'Py 中文字体（固定微软雅黑）、对白字号（默认 28）、**对话选择框字号**（默认 28，控制对话选项按钮）、字号偏移、切换快捷键（实时预览 `→ K_F8`）、四个开关（强制补丁语言 / 自动包裹界面文本 / 游戏内一键切换语言 / 翻译角色名默认不翻） |
| Unity 实时桥接 | 捕获队列状态、手动提交测试文本；GUI 启动时在后台线程托管 `127.0.0.1:8765` 的本地 HTTP 桥接供 BepInEx 插件调用。**注意：Unity 侧未测试**；若 8765 被旧版 `app.py` 占用会提示，只影响 Unity，Ren'Py 不受影响 |
| 术语表 | 添加/删除固定译法，参与提示词与缓存 key |
| 翻译提示词 | 直接编辑 system 提示词并保存/恢复默认；修改或恢复默认会清空译文缓存 |
| 运行日志 | 实时滚动日志（按级别着色）、缓存条目数、清空译文缓存 |

说明：桌面版为省资源，Unity 列表/日志只在对应标签页可见时刷新；勾选列使用自绘复选框（深色主题下清晰可见）；改完设置可直接扫描/翻译/写入（会自动保存配置），也可点「保存配置」。**单实例运行**：重复启动不会开出第二个窗口，而是把已打开的窗口切回前台。

## Unity 实时桥接（未测试，仅供参考）

> **再次强调：Unity 部分没有实际测试过，以下只是按设计写出的实现说明，不保证能编译或生效，具体如何适配完全不清楚。**

- 设计思路：BepInEx 插件用 Harmony 挂钩 `UnityEngine.UI.Text.set_text` 与 `TextMeshPro.TMP_Text.set_text`，把文本 POST 到 `http://127.0.0.1:8765/api/unity/capture`，再轮询 `/api/unity/result` 拿译文写回；后端复用同一套缓存与翻译队列。
- 现状：只有 `unity_plugin/TranslationBridge.cs`、`.csproj` 源码；作者环境没有 .NET SDK，**未编译、未运行、未进过任何 Unity 游戏**。编译方法、BepInEx 版本、IL2CPP 支持、字体替换等都可能存在问题，详见 [`unity_plugin/README.md`](unity_plugin/README.md)。
- 已知设计局限：只覆盖 `Text` / `TMP_Text` 的 `set_text`，图片文字、自定义渲染、动态位图字体不处理；走自定义 Localization / Addressables 的文本不一定经过 `set_text`。

## 与 MTool 的架构对照

| 层次 | MTool | 本项目 |
|---|---|---|
| 界面外壳 | NW.js (Chromium + Node) | Tkinter 原生桌面窗口（默认）/ 旧版网页控制台（可选） |
| 核心逻辑 | 编译成 V8 字节码（`loader.bin.*`） | 明文 Python，可直接改 |
| 引擎适配 | 私有 Hook DLL 矩阵 | Ren'Py 文件补丁；Unity BepInEx 插件（未测试） |
| 进程通信 | 本地 WebSocket `127.0.0.1:46918` | 本地 HTTP `127.0.0.1:8765` |
| 文本获取 | 挂钩 Win32/GDI+/V8/GDScript 等，只拿到即将渲染的文本，需先运行游戏 | Ren'Py 解析对白/`_()`/菜单/界面文本/角色名，界面文本自动补 `_()`；可选从 `.rpyc` 静态挖取（无需运行游戏、覆盖隐藏界面）；Unity 设计为挂钩 `set_text`（未测试） |
| 语言切换 | 内部运行时替换 | 生成 `config.language` 强制启用补丁语言；游戏内快捷键一键切换 |
| 字体处理 | 注入字体与字号修复 | Ren'Py `font_replacement_map` + 独立对白/选择框字号；角色名保留游戏原字号；Unity 插件设计为覆盖系统字体（未测试） |
| 翻译服务 | Bing / ChatGPT / DeepSeek / TrsNT 等 | LM Studio / OpenAI 兼容、谷歌免费接口、微软免费接口 |
| 译文缓存 | `TrsData.bin` | SQLite `data/translations.db` |
| 术语修正 | `CollData.json` 在线词库 | 本地术语表，参与缓存 key（仅 LM Studio 接口生效） |
| 离线游玩 | 支持 | Ren'Py 补丁写入后彻底离线；Unity 需后端在线 |

## API 一览

- `GET /api/status` — 服务状态、配置、缓存统计、日志
- `POST /api/config` — 保存配置
- `POST /api/config/test` — 测试当前翻译接口（LM Studio 拉取模型列表；免费接口实际试翻 Hello）
- `POST /api/translate` — 单句异步翻译，返回 key 与状态
- `GET /api/unity/result?key=...` — 轮询翻译结果
- `POST /api/renpy/extract` / `/api/renpy/translate/batch` / `/api/renpy/apply` — Ren'Py 流程（`extract` 传 `include_rpyc:true` 可从编译脚本静态补充提取，无需运行游戏）
- `POST /api/glossary/add` / `/api/glossary/delete` — 术语表
- `GET /api/unity/jobs` — Unity 捕获队列

## Ren'Py 生成的补丁文件

写入补丁时会生成：

- `game/tl/<lang>/strings.rpy` — `translate <lang> strings:` 块，内容是 `old/new` 字符串对，覆盖**对白、`_()` 字符串和菜单选项**。
- `game/mtool_local_notify.rpy` — 通知/提示文本的运行时翻译映射：`renpy.notify("...")` 的裸字符串没经过 `_()`，写进 `strings` 块不生效（很多游戏只发布 `.rpyc`，也无法回去补 `_()`），因此初始化后包装 `renpy.notify`，按原文精确匹配或 `%s` 格式模板匹配替换；只在中/补丁语言生效，F8 切回原语言后显示原文。
- `game/mtool_local_lang.rpy` — 语言设置。开启「游戏内一键切换语言」时包含 `config.keymap` 快捷键（默认 `K_F8`，界面里写 F8 会自动规范化）、`renpy.change_language()` 双向切换、overlay screen 捕获按键、`persistent` 记忆与启动时按记忆设置 `config.language`；关闭时只写 `init 200 python: config.language = "<lang>"`。删除该文件即恢复原语言。
- `game/tl/<lang>/fonts.rpy` — 设置 `gui.*_font` 与 `config.font_replacement_map`；「对白字号」作用于对白/界面/按钮/输入/标题等文本（叠加字号偏移）；「对话选择框字号」单独写入 `gui.choice_button_text_size`；**角色名字号不改**（不写 `gui.name_text_size`，保留游戏自身默认字号）。
  - 字体映射会同时收集**明文 `.rpy` 里引用的字体名、编译态 `.rpyc` 字符串常量里的字体名、以及游戏目录中实际存在的字体文件**（相对路径 + 文件名 + 扩展名大小写变体），再按 `(名称, bold, italic)` 精确枚举替换 —— 因为 Ren'Py 的 `get_font` 用样式里的字面量做精确键，不会自动补路径或忽略大小写。只发布 `.rpyc` 且样式显式指定字体的游戏（例如 `gui/fonts/OLDENGL.ttf`）因此也能被替换，避免出现中文方框。
- `game/fonts/mtool_cjk.ttc` — 从系统微软雅黑复制过来，扩展名随源文件。

## .rpyc 静态提取的兼容性

勾选「同时扫描编译脚本 .rpyc」后，工具直接从 `game/**/*.rpyc` 的 zlib+pickle 数据里挖字符串，**无需运行游戏、无需第三方库**，覆盖隐藏路线和条件界面。已针对不同 Ren'Py 版本做了通用化处理：

- 用标准库 `pickletools.genops` 按 pickle 协议安全解析（只读 opcode 取值、不执行反序列化），协议 2~5 都能读；自动跳过 RPC2 头部定位 zlib 流；
- 跳过已有同名明文 `.rpy` 的 `.rpyc`（明文已逐行精确扫描），只对「仅发布编译脚本」的 `.rpyc` 做补充；
- 过滤 Python 源码块（真实换行/`def`/`class`）、代码表达式（`not ...`、`("...")`、属性链、方法调用）、标签名、控制语句、坐标数值、媒体/字体路径等噪声；
- `renpy.notify(...)` 的提示文本始终从 `.rpy` 与 `.rpyc` 的 Python 块中收集，不依赖该开关；
- 已在多个不同的 Ren'Py 游戏上交叉验证（含明文为主、纯 `.rpyc` 发布等类型）。

局限：`.rpa` 归档内的脚本不在 `.rpyc` 扫描范围；极少数游戏脚本经过额外加密则无法静态读取，这种情况仍需先解包。

**关于界面文本为什么要改原脚本**：Ren'Py 的 `strings` 块只对对白、`_()` 包裹的字符串、菜单选项生效。screen 里裸写的 `textbutton "Start Game"` 这类界面文本不会被翻译。所以勾选「自动包裹界面文本」后，工具会把这类裸字符串改成 `textbutton _("Start Game")`——只加 `_()` 标记，不改显示逻辑，写前会把原 `.rpy` 备份成 `.bak.<时间戳>`，且重复写入是幂等的（不会重复包裹）。角色名 `Character("...")` 同理。

**包裹范围是严格按语法位置限定的**：只包裹界面语句行首的字面量（`text` / `textbutton` / `label` / `button` / `tooltip`）和 `Character("...")` 的第一个参数（动态角色名如 `Character("[persistent.y]")` 不包）。**不会**全局替换同名文本：菜单选项 `"India":` 必须保持裸字符串（包上 `_()` 会导致 Ren'Py 报 `expected menuitem`），`$ repadd("India", ...)`、列表/字典里的数据值不包（否则值被翻译会破坏游戏逻辑），对白也不包。

如果不想改动任何原脚本，取消勾选该选项即可，但那样只有对白/菜单/`_()` 文本会被翻译。

如果游戏启用了 `define config.defer_tl_scripts = True`，`tl/` 目录下的文件只能含 `translate` 块，本工具生成的文件符合这个要求。

## 限制与注意

- 这是**原型/个人工具**，不是 MTool 的等价替代：不支持 19 种引擎，不处理加密脚本、图片文字、自定义渲染管线。
- **抽取阶段的风险**：静态扫描只能靠规则过滤代码字符串。对白/菜单译文只写进 `translate strings` 表，不改原脚本；界面文本包裹只加 `_()` 标记、不改显示逻辑，且写前自动备份原 `.rpy`。抽取器已排除路径/图片/字体文件名，并跳过 `tl/` 目录。**补丁前请备份整个游戏或至少 `game/` 目录。**
- **免费接口的局限**：谷歌 / 微软免费接口是非官方网页通道，不需要 Key，但可能限流、需要代理（谷歌）或随时被上游关停/变更；不支持提示词与术语表，译文偏直译。重要作品仍建议用本地 LM Studio 或自建 OpenAI 兼容服务。
- **控制符校验**：模型译文如果丢失或改动 `[player]`、`{color=...}`、`\\n` 等标记，会被自动丢弃并重试；仍失败则跳过该条，不会写入。模型把重试/纠错提示词本身翻译回来时同样会被判定为无效译文并重试，不会当作译文缓存或写入补丁。免费接口同样受此校验，并会在整句被翻坏时改为只翻普通片段再把控制符拼回；纯占位符/纯符号文本原样保留、不送翻译。
- **old 全局唯一**：Ren'Py 的 `strings` 块要求同一原文只能出现一次，否则游戏启动报 `A translation for "X" already exists` 并崩溃。抽取阶段已按原文全局去重（`{#...}` 区分符视为不同条目），写入阶段再兜底去重一次。
- **避免语句属性误判**：`scrollbars "vertical"` 这类 screen 属性已通过关键字黑名单排除，不会当成"角色名+对白"抽进来。
- Ren'Py 只扫描明文的 `.rpy`。如果脚本在 `.rpa` 归档里，先用 `rpatool` 解包到 `game/` 目录。
- 恢复原版：删掉 `strings.rpy` / `fonts.rpy` / `mtool_local_lang.rpy`；如果被包裹过界面文本，还要把 `script.rpy.bak.<时间戳>` 改回 `script.rpy`（同目录 `*.rpy.bak.*` 即包裹前备份）。
- **Unity 插件当前只有源码，未编译、未测试，不保证可用**，详见 `unity_plugin/README.md`。
- **网络与隐私**：默认 LM Studio 请求只发往你配置的端点（默认本机 `127.0.0.1`）；选择谷歌/微软免费接口时，游戏文本会被发送到对应谷歌/微软服务器，请自行评估隐私、合规与网络条件。Unity 桥接只监听 `127.0.0.1:8765`。
- 请仅将本工具用于你有权翻译和修改的游戏；译文与游戏原作版权归各自权利人所有。

## 许可

[MIT License](LICENSE) · 本项目为 AI 生成产物，按「现状」提供，不附带任何明示或暗示的担保。
