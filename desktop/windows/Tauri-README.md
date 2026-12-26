# Game Localizer 桌面窗口

在安装了 Microsoft Edge WebView2 Runtime 的 Windows x64 上解压整个 ZIP，双击 **game-localizer-desktop.exe**，点击「选择项目根目录」。例如选择 `projects` 后，可以从「当前游戏」切换 `wot/project.yaml`、`tyr/project.yaml` 或更深层子目录里的配置。随包的 `projects` 目录也可以用于试用。

窗口查找根目录自身和各级子目录里的 `project.yaml`。列表显示游戏名和相对目录，可以区分同名游戏。目录里只有一个项目时会自动打开，有多个项目时选择要查看的游戏。切换游戏会回收上一个服务。新增或移除配置后点击「刷新列表」。桌面应用会在当前 Windows 用户的本地设置中记住根目录和上次成功打开的目录内项目。

## 接入新游戏

1. 选择可写的项目根目录，空目录也可以。点击「接入新游戏」，填写稳定的游戏 ID，选择独立的游戏资源目录、语言和格式。标准 Gettext 使用 msgid 作原文，键式 Gettext 使用 msgstr 作原文。JSON 要求对象数组，可分别指定键、原文和译文字段。Paradox YML 通过语言目录和文件头识别资源。
2. 点击「验证并创建」。扫描成功后会创建游戏 ID 对应的新目录并打开「翻译记忆库」。已有目录不会被覆盖。游戏目录里的文件保持原样，项目目录下的 .localizer 用于保存本游戏的 TM、运行记录和输出。
3. 点击「预检接入」核对已有译文。也可以查看空白 Seed 模板、复制另存为 UTF-8 JSON，按坐标补入经过审核的译文，再选择该文件预检。已有 TM 命中和受保护记录会保留。空译文留给后续任务。阻断项需先修正。
4. 复核全部可入库项，填写审核人并勾选确认后再写入。已有数据库会先备份。写入后检查 TM 命中和计划待译数量。确认结果适用于整批可入库项。

无需密钥即可预检和使用已有译文构建。仍有待译项时，进入「项目配置 → 模型服务」，填写兼容 OpenAI 的服务根地址、模型 ID 和密钥环境变量名。密钥值放在系统环境或任务指定的 `.env` 文件中。修改系统环境变量后请重新启动桌面程序。

点击「验证更改」查看差异、TM 命中和待译数量。确认后点击「保存并应用」，旧文件会备份到项目的 `.localizer/config-backups/`。再回到「新建翻译任务」重新预检。保存配置不会写入 TM 或调用模型。多资源环境下，资源目录只影响当前环境，其他设置在该项目内共享。需要恢复时关闭项目，用对应备份还原 `project.yaml`，再打开项目。

「本地分词器」可以选择已缓存的仓库 ID，留空使用内置估算器。初始化、修改服务端模型 ID 或选择分词器和版本后，窗口会离线加载当前分词器并测试编码。缺少缓存时，点击「下载分词器」即可下载所选版本的分词器文件并自动重新校验。下载会跳过模型权重，保留当前表单和 TM。已保存「仅使用本地缓存」时请先修改加载策略并保存。环境离线时下载也会禁用。仅靠 TM 即可完成的任务无需分词器缓存。

## 打开和运行已有项目

「打开单个文件」也支持直接选择 `.yaml` 或 `.yml`。配置可使用 UTF-8 或带 BOM 的 UTF-8。窗口读取项目 ID，Python 再校验配置。窗口在启动消息和健康响应中核对协议版本、子进程 PID、项目 ID、配置路径、端口和任务执行模式，再显示 Dashboard。

在「启动本地任务」中选择资源环境和「构建模式」。预检完成后点击「启动翻译任务」。正式构建使用 `release`，并沿用项目的质量门。项目的环境变量与 `.env` 发现规则和 Web Dashboard 一致。运行记录和产物写入项目 YAML 指定的目录。

选中已通过质量门的运行后，可在「制品」页发布到项目配置的目标。Windows 桌面包包含 Cloudflare R2 和阿里云 OSS 的 SDK。GitHub 发布使用 Windows 证书链验证，并遵循通过 `SSL_CERT_FILE` 或 `SSL_CERT_DIR` 显式指定的 CA 设置。已有制品可以直接补发，已发布且摘要相同的对象会跳过。

排队任务、运行中的任务或进行中的预检会暂缓切换项目和正常关窗。任务完成后可继续。正常退出时，窗口回收本次服务。强制结束窗口会中断本次服务及其任务。

若窗口提示缺少 `localizer-sidecar.exe` 或 `_internal\python310.dll`，请先将 ZIP 全部提取，保持这两项与窗口程序同目录。

## 检查 TM 健康状态

在支持本地任务的「翻译记忆库」中找到「TM 健康审计」，选择当前资源、全部资源环境或仅检查 TM，点击「运行审计」。展开一条发现可查看证据及后续建议。「导出审计报告」会选中 JSON 文本，可复制保存为 `tm-audit.json`。横线表示证据不足或未检查。审计不修改 TM、不调用模型，也不会替代发布门控。

## 从源码构建

在 Windows x64 工作树中准备 Rust MSVC、Visual Studio C++ 构建工具、Windows SDK，以及含 PyInstaller 和项目 `tokenizer-huggingface`、`artifact-aes`、`publish-all`、`desktop-windows` extras 的 Python 3.10 环境。运行下列命令会重新构建服务和窗口，输出 `dist/game-localizer-desktop-windows-x64.zip`。

```powershell
.\desktop\windows\build-tauri.ps1 -Python .\.venv\Scripts\python.exe
```

构建脚本按 Windows x64 目标命名外部程序，并把 PyInstaller 的运行库放在服务旁。参见 [Tauri 2 外部程序文档](https://v2.tauri.app/develop/sidecar/)。

在已安装构建依赖、`pywin32` 和 `websocket-client` 的 Windows 测试环境中，可运行以下验收。脚本在本机私有桌面使用临时项目和独立 WebView2 配置，输出截图、退出耗时和分发包哈希。

```powershell
python desktop/windows/tests/window_acceptance.py dist/game-localizer-desktop-windows-x64.zip dist/tauri-window-validation
```
