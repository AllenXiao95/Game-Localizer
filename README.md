<p align="center">
  <img src="assets/game-localizer-logo.png" alt="Game Localizer" width="720">
</p>

# Game Localizer

**简体中文** | [English](README.en.md) · **0.2.0** · [使用文档](https://allenxiao95.github.io/Game-Localizer/) · [变更记录](CHANGELOG.md)

Game Localizer 帮助汉化团队在游戏更新后复用已经校对的译文。每个游戏都有独立的 SQLite 翻译记忆库（TM）。导入新版资源后，先看哪些词条可以复用、哪些已有译文需要核对，再决定如何补齐剩余文本。

<p align="center">
  <img src="assets/dashboard-overview.png" alt="Harbor 示例的接入预检。17 条文本中 12 条命中 TM，3 条已有译文可供审核，2 条待译。">
</p>

上图是示例游戏 Harbor 的一次版本更新。17 条文本中，12 条命中 TM，另有 3 条随资源提供了译文。核对这 3 条并确认入库后，**只剩 2 条需要翻译**。整个接入过程可以离线完成。

## 快速开始

### Web 工作台

在仓库根目录打开 PowerShell，使用 Python 3.10 或更高版本运行示例。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[all]"
localizer dashboard projects/example/project.yaml --host 127.0.0.1 --port 8080
```

打开 <http://127.0.0.1:8080>，进入 **翻译记忆库 → 接入已有汉化 → 预检接入**。预检不会写入 TM 或调用模型。仓库内置的 Example Game 可用于熟悉界面，截图使用的是另一组演示文本。

### Windows 桌面端

在安装了 WebView2 的 Windows x64 上，完整解压 Tauri 桌面包，运行 `game-localizer-desktop.exe`，选择项目根目录。可以打开已有的 `project.yaml`，也可以点击 **接入新游戏**。桌面包内含 Python 服务，与 Web 共用翻译计划、TM 和质量检查。[从源码构建桌面包](desktop/windows/Tauri-README.md#从源码构建)

## 接入自己的游戏

1. **创建项目。** 用桌面向导或 [`localizer project-init`](docs/tm-onboarding.md) 选择资源目录、语言和格式。支持 Gettext PO/MO、ParaTranz JSON 和 Paradox YAML。给每个游戏分配稳定的 ID，更新版本时沿用原项目。
2. **核对已有译文。** 预检资源自带的译文，或用 Seed 文件补充外部译文。复核整批候选并填写审核人后，确认写入。写入前会备份已有数据库，保留已命中和受保护的记录。
3. **补齐待译内容。** 全部命中时可直接离线构建。需要模型辅助时，在 **项目配置 → 模型服务** 填写兼容 OpenAI 的服务地址、模型 ID 和密钥环境变量名。保存前可预览差异和待译数量，保存时自动备份 `project.yaml`。
4. **检查并构建。** 检查占位符、术语和源语言残留，按需进行单人定点修订。先生成 `preview`，通过质量门（QualityGate）后再生成 `release`。发布到本地目录、GitHub Releases、Cloudflare R2 或阿里云 OSS 需要单独操作。

**本地分词器是可选项。** Web 与 Tauri 会在初始化、修改模型或切换分词器版本时离线检查缓存。缺失时，在 **项目配置 → 模型服务 → 本地分词器** 点击 **下载分词器**。程序只下载所选版本的分词器文件，并自动重新加载、测试编码。下载不包含模型权重，也不会保存表单或修改 TM。离线模式下可继续使用已有译文。[查看缓存与下载策略](docs/project-configuration.md)

## 文档与开发

- [首次安装](docs/getting-started.md) · [使用指南](docs/usage.md) · [项目配置](docs/project-configuration.md)
- [接入游戏与已有汉化](docs/tm-onboarding.md) · [TM 与 SQLite](docs/translation-memory.md) · [核心架构与适配器契约](docs/core-architecture.md)
- [参与贡献](CONTRIBUTING.md) · [安全策略](SECURITY.md) · [Issue 跟踪](https://github.com/AllenXiao95/Game-Localizer/issues) · [M8 路线图](docs/milestone-m8-agent-client.md)

```powershell
python -X utf8 -m unittest discover -s tests
python -m pip install -e ".[docs]"
mkdocs build --strict
```

项目源于对《坦克世界》（Mir Tankov）俄服中文本地化的长期维护，2026 年 8 月开源。适配器从原始资源提取翻译单元，构建时沿用原文件结构回写译文。TM 保存译文、来源与审核状态。游戏资源和发布元数据独立维护在 [`tanki-i18n-metadata`](https://github.com/AllenXiao95/tanki-i18n-metadata)。

当前版本面向本机单人操作，社区平台集成支持离线同步。远端发布还需要配置对应的依赖、凭据和授权。

## 许可证

本项目采用 [GNU General Public License v3.0 或任何后续版本](LICENSE)（`GPL-3.0-or-later`）。第三方依赖与外部资源遵循各自的许可证。
