# Unity 桥接插件（BepInEx）

> **⚠️ 未测试 / 未编译 / AI 生成**：本目录只有 AI 生成的 C# 源码，作者**从未编译过，也从未在任何 Unity 游戏中运行或测试过**，是否可用、如何适配完全不清楚。以下内容只是按设计写出的实现说明，仅供参考，请自行判断和修改。

这个插件把 Unity 游戏里 `UnityEngine.UI.Text` / `TextMeshPro.TMP_Text` 显示的文本发到 MToolLocal 后端，拿到译文后再写回组件。**不修改游戏资源文件**。

## 当前状态

作者环境中没有 .NET SDK，所以这里只提供源码和工程文件，**没有预编译 DLL，也没有测试过**。若想尝试编译：

1. 安装 .NET SDK 6 或更高版本（https://dotnet.microsoft.com/download）。
2. 游戏目录安装 BepInEx 5.x（Mono 游戏）或 BepInEx 6（IL2CPP 游戏，需要额外适配 `Il2CppInterop`，本工程面向 BepInEx 5 / Mono）。
3. 修改 `TranslationBridge.csproj` 里的 `BepInExDir` 和 `UnityManaged`，指向你游戏实际的目录。
4. 在该目录执行：

```bat
dotnet build TranslationBridge.csproj -c Release
```

5. 把 `bin\Release\netstandard2.1\MToolLocalBridge.dll` 复制到 `游戏目录\BepInEx\plugins\`。

## 配置

第一次运行后会在 `BepInEx\config\com.mtoollocal.bridge.cfg` 生成配置：

- `Endpoint` 默认 `http://127.0.0.1:8765`
- `FontFamily` 默认空。若译文出现方框/缺字，填一个系统已安装的中文字体族名，例如 `Microsoft YaHei`。插件会在写入译文时把 UGUI `Text` 换成系统动态字体，并尝试为 TMP_Text 创建对应的 TMP_FontAsset。

先用 `start.bat` 启动 MToolLocal 控制台，再启动游戏。

## 工作流程

1. 插件拦截 `set_text`，计算文本 SHA256 前 16 字节作为 key。
2. POST 到 `http://127.0.0.1:8765/api/unity/capture`。
3. 后端查缓存；命中则直接返回，未命中则进入本地 LM Studio 翻译队列。
4. 插件每 0.3 秒轮询 `/api/unity/result?key=...`，拿到译文后写回组件。
5. 写回时设置 `changing` 标记避免递归触发 Hook。

## 已知限制

- 只覆盖 `Text` 和 `TMP_Text` 的 `set_text`。图片里的文字、UGUI 之外的自定义渲染、动态生成的位图字体不处理。
- 有些游戏用自定义 Localization / Addressables，文本经过多层封装，不一定经过 `set_text`；这类游戏需要加专门的补丁。
- IL2CPP 游戏请用 BepInEx 6 + Il2CppInterop，并把 `UnityEngine.UI.Text` 的引用改为 IL2CPP 互操作类型。
- 如果游戏文本更新极快（每帧变化），会在后端产生大量排队；可在控制台手动清空缓存并限制源文本长度。
