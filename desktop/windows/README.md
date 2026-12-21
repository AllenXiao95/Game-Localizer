# Windows x64 只读 Dashboard 服务

独立的 Tauri 2 窗口提供原生项目选择和子进程托管。构建与使用说明见仓库中的 `desktop/windows/Tauri-README.md`。

解压完整 ZIP，双击根目录的 `Open Dashboard.cmd`。默认浏览器会打开随包的 Example Game。也可以把自己的 `project.yaml` 拖到该入口上，以只读方式查看项目。使用期间保持控制台窗口打开，结束时在其中输入 `shutdown` 并回车，或关闭该窗口。

从 PowerShell 手动启动相同服务时，运行以下命令。

```powershell
.\localizer-sidecar\localizer-sidecar.exe desktop-server --config .\projects\example\project.yaml
```

首行 JSON 含有 `protocol_version`、`pid`、`port`、`project_id` 和 `mode`。在浏览器打开 `http://127.0.0.1:<port>/`，将 `<port>` 换成本次返回的数字。保留控制台窗口，输入 `shutdown` 并回车可退出。父进程托管时保持标准输入管道打开，关闭管道也会退出。启动错误输出到标准错误。

桌面服务使用系统分配的回环端口。项目从指定的 YAML 加载，相对路径以配置文件所在目录为基准。多资源目录项目可以传 `--variant <名称>`。桌面模式跳过项目 dotenv 加载，通过现有运行文件和报告展示进度、QA 和发布结果。实时 TM 统计在桌面模式下暂停，避免 SQLite 在项目旁创建 WAL 辅助文件。现有 CLI 的入口是 `localizer dashboard`。

在干净 Windows 的 PowerShell 中运行下列验收。脚本还会核对解释器 DLL 来自解压包、写请求被拒绝、服务退出后释放端口。

```powershell
.\verify.ps1 -RequireNoHostPython
```

在装有开发工具的电脑上运行 `.\verify.ps1` 可以单独验证应用包。浏览器验收时打开示例，检查项目名 Example Game，切换中英文，并打开运行记录。

## 从源码构建

在 Windows x64 工作树中准备专用 Python 3.10 虚拟环境。以下命令以已创建的 `.venv` 为例。构建需要 Git 和 Windows 自带的 tar。

```powershell
.\.venv\Scripts\python.exe -m pip install . PyInstaller==6.18.0
.\desktop\windows\build.ps1 -Python .\.venv\Scripts\python.exe
```

可分发包输出到 `dist/desktop-sidecar-windows-x64.zip`。发布目录包含 exe、配套运行库、公开示例和验收脚本。
