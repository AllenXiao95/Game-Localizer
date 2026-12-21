[CmdletBinding()]
param(
    [string]$Python = (Join-Path $PSScriptRoot '..\..\.venv\Scripts\python.exe'),
    [switch]$WithTasks
)

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$pythonPath = (Resolve-Path -LiteralPath $Python).Path
$work = Join-Path $project 'build\desktop-sidecar'
$bundle = Join-Path $project 'dist\desktop-sidecar-windows-x64'
$zip = "$bundle.zip"
$previousCache = $env:PYINSTALLER_CONFIG_DIR
Push-Location $project
try {
    & $pythonPath -I -c "import sys, platform, PyInstaller; print(sys.executable, sys.version.split()[0], PyInstaller.__version__); sys.exit(0 if sys.platform == 'win32' and platform.machine().lower() in ('amd64', 'x86_64') and sys.maxsize > 2**32 else 1)"
    if ($LASTEXITCODE -ne 0) { throw 'A Windows x64 build environment with PyInstaller is required.' }
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $work 'cache'
    New-Item -ItemType Directory -Path $work -Force | Out-Null
    $taskModules = @()
    if ($WithTasks) {
        & $pythonPath -I -c "from transformers import AutoTokenizer; import pyzipper; import boto3; import oss2; import truststore"
        if ($LASTEXITCODE -ne 0) {
            throw 'Install the tokenizer-huggingface, artifact-aes, publish-all, and desktop-windows extras in the build environment.'
        }
        $taskModules = @(
            '--hidden-import', 'transformers.models.auto.tokenization_auto',
            '--hidden-import', 'transformers.tokenization_utils_fast',
            '--hidden-import', 'transformers.models.bert.tokenization_bert_fast',
            '--hidden-import', 'transformers.models.qwen2.tokenization_qwen2_fast',
            '--hidden-import', 'boto3',
            '--hidden-import', 'oss2',
            '--hidden-import', 'truststore'
        )
    }
    & $pythonPath -m PyInstaller --noconfirm --noupx --onedir --console --name localizer-sidecar `
        --paths src --collect-data localizer.web --collect-submodules localizer.adapters.resources `
        @taskModules --specpath $work --workpath $work `
        --distpath $bundle src/localizer/desktop_sidecar.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed.' }

    # Export tracked sample files from Git instead of reading local project data.
    $example = Join-Path $work 'example.zip'
    & git archive --format=zip "--output=$example" HEAD -- projects/example
    if ($LASTEXITCODE -ne 0) { throw 'Could not export the public example.' }
    Expand-Archive -LiteralPath $example -DestinationPath $bundle -Force
    $launcherFiles = @('Open Dashboard.cmd','verify.ps1','README.md')
    foreach ($name in $launcherFiles) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $bundle
    }
    $sampleFiles = @(& git ls-tree -r --name-only HEAD -- projects/example)
    if ($LASTEXITCODE -ne 0 -or !$sampleFiles) { throw 'Could not list the example files.' }
    $entries = @('localizer-sidecar') + $launcherFiles + $sampleFiles
    & tar.exe -a -cf "$zip.tmp.zip" -C $bundle @entries
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the ZIP.' }
    Move-Item -LiteralPath "$zip.tmp.zip" -Destination $zip -Force
    Get-FileHash -Algorithm SHA256 -LiteralPath $zip
} finally {
    $env:PYINSTALLER_CONFIG_DIR = $previousCache
    Pop-Location
}
