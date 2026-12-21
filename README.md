# Game Localizer

**English** · [简体中文](README.zh-CN.md) · [Docs](https://allenxiao95.github.io/Game-Localizer/en/) · [v0.2.0](https://github.com/AllenXiao95/Game-Localizer/tree/v0.2.0)

Reuse reviewed translations when a game updates. Game Localizer checks new resources against the game's SQLite translation memory (TM), shows which entries need attention, and builds localized files in their original format.

The CLI, web dashboard and Windows app share the same TM and quality checks. They support **Gettext PO/MO**, **ParaTranz JSON** and **Paradox YAML**.

## Try the sample

Activate a [Python 3.10+ virtual environment](docs/en/getting-started.md) in the repository root. After installation, you can preview an import offline without an API key.

```sh
python -m pip install -e ".[all]"
cd projects/example
localizer tm-onboard project.yaml
localizer dashboard project.yaml
```

On a fresh checkout, the CLI reports **6 pending entries** in `messages.po`. Open [the dashboard](http://127.0.0.1:8765) and select **Translation memory → Preview import** to see the same entries. Previewing leaves the TM unchanged. Press Ctrl+C in the terminal to stop the dashboard.

**Using the Windows app?** Extract the Windows x64 ZIP, run `game-localizer-desktop.exe` and select the bundled `projects` folder. The app includes Python and requires WebView2.

## How much is left to translate?

The screenshot shows an update to a second demo game, Harbor. **12 of 17 entries** already match the TM. The new resource file includes three more translations for review. Only **two entries** still need translation.

![Harbor import preview showing 12 TM hits, three translations awaiting review and two untranslated entries](assets/dashboard-overview-en.png)

## Localize your own game

1. **Create a project** with the Windows wizard or [`localizer project-init`](docs/en/tm-onboarding.md). Keep the same project ID and TM across updates.
2. **Review existing translations** from game resources or a Seed file. Confirm the full batch with a reviewer name. The import backs up an existing TM and preserves matching and protected entries.
3. **Translate the remaining entries** by hand or with an [OpenAI-compatible provider](docs/en/project-configuration.md). With complete TM coverage, you can build offline.
4. **Check the build** for placeholder errors, terminology and leftover source text. The dashboard supports targeted single-user revision. Inspect a `preview` before creating a quality-gated `release`. [Publishing](docs/en/usage.md) is a separate action.

<details>
<summary>Optional model and tokenizer settings</summary>

Under **Project settings → Model provider**, enter the endpoint, model ID and name of the API key environment variable. Review the effect on TM hits and pending entries before saving. Saving backs up `project.yaml`.

Web and desktop check the selected tokenizer locally. If files are missing and downloads are allowed, choose **Local tokenizer → Download tokenizer**. The app skips model weights, reloads the tokenizer and tests encoding. Your draft and TM stay unchanged.

</details>

## Development

[Contributing](CONTRIBUTING.md) · [Architecture](docs/en/core-architecture.md) · [TM and SQLite](docs/en/translation-memory.md) · [Changelog](CHANGELOG.md) · [Roadmap](docs/en/milestone-m8-agent-client.md) · [Issues](https://github.com/AllenXiao95/Game-Localizer/issues) · [Security](SECURITY.md)

<details>
<summary>Build the Windows desktop app</summary>

Use Python 3.10 on Windows x64 with the Rust MSVC toolchain, Visual Studio C++ Build Tools and the Windows SDK. In PowerShell, activate `.venv` in the repository root.

```powershell
python -m pip install -e ".[all,desktop-windows]" pyinstaller
.\desktop\windows\build-tauri.ps1 -Python .\.venv\Scripts\python.exe
```

The build writes `dist/game-localizer-desktop-windows-x64.zip`. See the [Windows build and verification guide](desktop/windows/Tauri-README.md) in Chinese.

</details>

<details>
<summary>Run tests and build the documentation</summary>

Run these commands from the repository root.

```sh
python -X utf8 -m unittest discover -s tests
python -m pip install -e ".[docs]"
mkdocs build --strict
```

</details>

## Background and license

Game Localizer grew out of maintaining the Chinese localization of *Mir Tankov*. Game resources and release metadata live in [`tanki-i18n-metadata`](https://github.com/AllenXiao95/tanki-i18n-metadata).

Licensed under [GPL-3.0-or-later](LICENSE). Third-party dependencies and external resources retain their own licenses.
