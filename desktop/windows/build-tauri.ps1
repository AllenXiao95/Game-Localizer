[CmdletBinding()]
param(
    [string]$Python = (Join-Path $PSScriptRoot '..\..\.venv\Scripts\python.exe'),
    [string]$Cargo = 'cargo',
    [string]$OutputZip
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$crate = Join-Path $repo 'desktop\src-tauri'
$target = Join-Path $repo 'build\tauri-target'
$external = Join-Path $crate 'binaries'
$sidecar = Join-Path $repo 'dist\desktop-sidecar-windows-x64'
$service = Join-Path $sidecar 'localizer-sidecar'
$zip = if ($OutputZip) { [IO.Path]::GetFullPath($OutputZip) } else { Join-Path $repo 'dist\game-localizer-desktop-windows-x64.zip' }
$triple = 'x86_64-pc-windows-msvc'

& (Join-Path $PSScriptRoot 'build.ps1') -Python $Python -WithTasks
New-Item -ItemType Directory -Path $external -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $service 'localizer-sidecar.exe') -Destination (Join-Path $external "localizer-sidecar-$triple.exe") -Force
& $Cargo build --release --locked --manifest-path (Join-Path $crate 'Cargo.toml') --target $triple --target-dir $target
if ($LASTEXITCODE -ne 0) { throw 'Tauri build failed.' }

$release = Join-Path $target "$triple\release"
$samples = @(& git -C $repo ls-tree -r --name-only HEAD -- projects/example)
if ($LASTEXITCODE -ne 0 -or !$samples) { throw 'Could not list the public project files.' }
# Archive only this build and the tracked example, including the Python onedir runtime.
& tar.exe -a -cf "$zip.tmp.zip" -C $release game-localizer-desktop.exe -C $service localizer-sidecar.exe _internal -C $sidecar @samples -C $PSScriptRoot Tauri-README.md
if ($LASTEXITCODE -ne 0) { throw 'Cannot create the desktop ZIP.' }
Move-Item -LiteralPath "$zip.tmp.zip" -Destination $zip -Force
Get-FileHash -Algorithm SHA256 -LiteralPath $zip
