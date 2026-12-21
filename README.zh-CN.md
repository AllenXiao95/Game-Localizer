# Game Localizer

[English](README.md) · **简体中文** · [文档](https://allenxiao95.github.io/Game-Localizer/) · [v0.2.0](https://github.com/AllenXiao95/Game-Localizer/tree/v0.2.0)

游戏更新后，先复用已经校对的译文。Game Localizer 将新版资源与该游戏的 SQLite 翻译记忆库（TM）逐条比对，列出需要复核和补译的内容，再按原始文件结构生成汉化资源。

命令行、Web 工作台和 Windows 桌面端共用同一套 TM 和质量检查，支持 **Gettext PO/MO**、**ParaTranz JSON** 和 **Paradox YAML**。

## 试用内置示例

在仓库根目录激活 [Python 3.10 或更高版本的虚拟环境](docs/getting-started.md)。安装完成后可以离线预检，无需 API 密钥。

```sh
python -m pip install -e ".[all]"
cd projects/example
localizer tm-onboard project.yaml
localizer dashboard project.yaml
```

首次运行时，命令行会显示 `messages.po` 中有 **6 条待译文本**。打开[本地工作台](http://127.0.0.1:8765)，选择 **翻译记忆库 → 预检接入**，即可查看这 6 条文本。预检不会写入 TM。试用结束后，在终端按 Ctrl+C 停止工作台。

如果使用 **Windows 桌面端**，完整解压 Windows x64 桌面包，运行 `game-localizer-desktop.exe`，选择随包的 `projects` 目录即可试用。桌面包内含 Python，运行时需要 WebView2。

## 游戏更新后，还要翻译多少？

下图展示了另一个示例游戏 Harbor 的版本更新。新版资源共有 17 条文本，**12 条命中 TM**，另有 3 条随资源提供了译文，等待人工核对。需要补译的只有 **2 条**。

![Harbor 接入预检，显示 12 条 TM 命中、3 条可审核入库的译文和 2 条待译文本](assets/dashboard-overview.png)

## 接入自己的游戏

1. **创建项目**。使用桌面端的「接入新游戏」向导或 [`localizer project-init`](docs/tm-onboarding.md)。同一游戏更新时沿用原项目 ID 和 TM。
2. **核对已有译文**。从游戏资源或 Seed 文件中预检译文。复核整批候选并填写审核人后，确认入库。写入前会备份已有数据库，保留已命中和受保护的记录。
3. **补齐待译内容**。可以人工补译，也可以[配置兼容 OpenAI 的模型服务](docs/project-configuration.md)。TM 全部命中时可以直接离线构建。
4. **检查并构建**。检查占位符、术语和源语言残留，在工作台进行单人定点修订。先检查 `preview`，通过质量门后再生成 `release`。[发布制品](docs/usage.md)需要单独操作。

<details>
<summary>可选的模型服务和分词器设置</summary>

在 **项目配置 → 模型服务** 中填写服务地址、模型 ID 和密钥环境变量名。保存前可核对 TM 命中和待译数量的变化，保存时会自动备份 `project.yaml`。

Web 和桌面端都会在本地检查所选分词器。如果缺少缓存且允许下载，点击 **本地分词器 → 下载分词器**。程序会跳过模型权重，下载后自动重新加载分词器并测试编码。下载不会保存表单或修改 TM。

</details>

## 开发与贡献

[参与贡献](CONTRIBUTING.md) · [核心架构](docs/core-architecture.md) · [TM 与 SQLite](docs/translation-memory.md) · [变更记录](CHANGELOG.md) · [路线图](docs/milestone-m8-agent-client.md) · [问题跟踪](https://github.com/AllenXiao95/Game-Localizer/issues) · [安全策略](SECURITY.md)

<details>
<summary>从源码构建 Windows 桌面端</summary>

在 Windows x64 上准备 Python 3.10、Rust MSVC 工具链、Visual Studio C++ 构建工具和 Windows SDK。在仓库根目录打开 PowerShell，激活 `.venv` 后执行以下命令。

```powershell
python -m pip install -e ".[all,desktop-windows]" pyinstaller
.\desktop\windows\build-tauri.ps1 -Python .\.venv\Scripts\python.exe
```

产物位于 `dist/game-localizer-desktop-windows-x64.zip`。详见[桌面端构建与验收指南](desktop/windows/Tauri-README.md)。

</details>

<details>
<summary>运行测试并构建文档</summary>

在仓库根目录执行以下命令。

```sh
python -X utf8 -m unittest discover -s tests
python -m pip install -e ".[docs]"
mkdocs build --strict
```

</details>

## 项目背景与许可

Game Localizer 源于对《坦克世界》（Mir Tankov）俄服中文本地化的长期维护。游戏资源和发布元数据独立维护在 [`tanki-i18n-metadata`](https://github.com/AllenXiao95/tanki-i18n-metadata)。

本项目采用 [GPL-3.0-or-later](LICENSE) 许可证。第三方依赖和外部资源遵循各自的许可证。
