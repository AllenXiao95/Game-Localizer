<p align="center">
  <img src="assets/game-localizer-logo.png" alt="Game Localizer" width="720">
</p>

# Game Localizer

[简体中文](README.md) | **English** · **0.2.0** · [Documentation](https://allenxiao95.github.io/Game-Localizer/en/) · [Changelog](CHANGELOG.md)

Game Localizer helps teams carry reviewed translations forward when a game changes. Each game has its own SQLite translation memory (TM). Load the new resources to see which translations you can reuse, which ones need review, and how much work remains.

<p align="center">
  <img src="assets/dashboard-overview-en.png" alt="Harbor import preview showing 12 TM hits, 3 embedded translations to review and 2 pending entries out of 17.">
</p>

In this update to the demo game Harbor, 12 of 17 entries match the TM. The resource file supplies translations for three more. Review and import those three and **only two entries need translating**. The entire import works offline.

## Quick start

### Web dashboard

From the repository root, run the following in PowerShell with Python 3.10 or later.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[all]"
localizer dashboard projects/example/project.yaml --host 127.0.0.1 --port 8080
```

Open <http://127.0.0.1:8080> and select **Translation memory → Import existing translations → Preview import**. The preview leaves the TM unchanged and makes no model calls. The bundled Example Game uses different sample text from the Harbor screenshot.

### Windows desktop

On Windows x64 with WebView2, extract the entire Tauri ZIP, run `game-localizer-desktop.exe` and choose a project folder. Open an existing `project.yaml` or select **接入新游戏** to add a game. The package includes its own Python service. The desktop and web interfaces use the same planner, TM and quality checks.

To build the ZIP from source, install the Rust MSVC toolchain, Visual Studio C++ Build Tools and Windows SDK. In the Python 3.10 environment above, run the following commands. See the [Windows build and verification guide](desktop/windows/Tauri-README.md) in Chinese for details.

```powershell
python -m pip install -e ".[all,desktop-windows]" pyinstaller
.\desktop\windows\build-tauri.ps1 -Python .\.venv\Scripts\python.exe
```

## Bring your own game

1. **Create a project.** Use the desktop wizard or [`localizer project-init`](docs/en/tm-onboarding.md) to select a resource folder, language pair and format. Game Localizer supports Gettext PO/MO, ParaTranz JSON and Paradox YAML. Give each game a stable ID and keep the same project across updates.
2. **Review existing translations.** Preview translations embedded in the resources or supply a Seed file. Review the entire batch, enter a reviewer name and confirm the import. Existing databases are backed up before writes. Matching and protected entries stay intact.
3. **Translate the gaps.** With full TM coverage you can build offline. For model assistance, enter an OpenAI-compatible endpoint, model ID and API key environment variable name under **Project settings → Model provider**. Preview the changes and pending count before saving. Saving creates a backup of `project.yaml`.
4. **Check and build.** Check placeholders, terminology and leftover source text. The dashboard supports targeted single-user revision. Build a `preview` and run the quality gate before creating a `release`. Publishing to a local folder, GitHub Releases, Cloudflare R2 or Alibaba Cloud OSS is a separate step.

**Local tokenizers are optional.** Web and Tauri check the local cache at startup and when you change the model, tokenizer or revision. If files are missing, choose **Project settings → Model provider → Local tokenizer → Download tokenizer**. The app fetches the selected tokenizer files, reloads them locally and tests encoding. It skips model weights and leaves your draft and TM untouched. You can still reuse translations offline. [Cache and download settings](docs/en/project-configuration.md)

## Documentation and development

- [First-time setup](docs/en/getting-started.md) · [Usage guide](docs/en/usage.md) · [Project settings](docs/en/project-configuration.md)
- [Add a game and import translations](docs/en/tm-onboarding.md) · [TM and SQLite](docs/en/translation-memory.md) · [Architecture and adapter contract](docs/en/core-architecture.md)
- [Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md) · [Issues](https://github.com/AllenXiao95/Game-Localizer/issues) · [M8 roadmap](docs/en/milestone-m8-agent-client.md)

```powershell
python -X utf8 -m unittest discover -s tests
python -m pip install -e ".[docs]"
mkdocs build --strict
```

The project grew out of years of maintaining the Chinese localization of *Mir Tankov* and was open-sourced in August 2026. Adapters extract translation units and write translations back using the original resource structure. The TM records translations, provenance and review state. Game-specific resources and release metadata live in [`tanki-i18n-metadata`](https://github.com/AllenXiao95/tanki-i18n-metadata).

The current version targets local, single-user workflows. Community platform integration supports offline synchronization. Remote publishing requires the relevant dependencies, credentials and authorization.

## License

Game Localizer is licensed under the [GNU General Public License v3.0 or later](LICENSE) (`GPL-3.0-or-later`). Third-party dependencies and external resources retain their own licenses.
