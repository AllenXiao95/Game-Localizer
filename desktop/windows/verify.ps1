[CmdletBinding()]
param(
    [string]$Bundle = $PSScriptRoot,
    [switch]$RequireNoHostPython
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Net.Http
$bundlePath = (Resolve-Path -LiteralPath $Bundle).Path
$exe = Join-Path $bundlePath 'localizer-sidecar\localizer-sidecar.exe'
$config = Join-Path $bundlePath 'projects\example\project.yaml'
$hostPython = @(Get-Command python,python3,py,conda -CommandType Application -All -ErrorAction SilentlyContinue |
    Where-Object { $_.Source -notlike '*\Microsoft\WindowsApps\*' })
$pythonRegistry = @('HKCU:\SOFTWARE\Python','HKLM:\SOFTWARE\Python','HKLM:\SOFTWARE\WOW6432Node\Python') |
    Where-Object { Test-Path -LiteralPath $_ }
if ($RequireNoHostPython -and ($hostPython -or $pythonRegistry)) {
    throw 'The clean-machine check detected a Python command or registered runtime.'
}
$start = New-Object Diagnostics.ProcessStartInfo
$start.FileName = $exe
$start.Arguments = 'desktop-server --port 0 --config "' + $config + '"'
$start.WorkingDirectory = [System.IO.Path]::GetTempPath()
$start.UseShellExecute = $false
$start.CreateNoWindow = $true
$start.RedirectStandardInput = $true
$start.RedirectStandardOutput = $true
$start.RedirectStandardError = $true
$start.EnvironmentVariables.Clear()
foreach ($name in 'SystemRoot','SystemDrive','WINDIR','TEMP','TMP','USERPROFILE') {
    $value = [Environment]::GetEnvironmentVariable($name)
    if ($value) { $start.EnvironmentVariables[$name] = $value }
}
$start.EnvironmentVariables['PATH'] = "$env:SystemRoot\System32;$env:SystemRoot"
$handler = New-Object Net.Http.HttpClientHandler
$handler.UseProxy = $false
$client = New-Object Net.Http.HttpClient($handler)
$client.Timeout = [TimeSpan]::FromSeconds(5)
$process = [Diagnostics.Process]::Start($start)
try {
    $errors = $process.StandardError.ReadToEndAsync()
    $line = $process.StandardOutput.ReadLineAsync()
    if (!$line.Wait(30000)) { throw 'Startup handshake timed out.' }
    if (!$line.Result) {
        if ($process.WaitForExit(2000)) { throw ('Sidecar startup failed. ' + $errors.Result.Trim()) }
        throw 'Sidecar closed stdout before the handshake.'
    }
    $hello = $line.Result | ConvertFrom-Json
    if ($hello.protocol_version -ne 1 -or $hello.mode -ne 'read_only' -or
        $hello.pid -ne $process.Id -or $hello.project_id -ne 'example-game' -or
        $hello.port -lt 1 -or $hello.port -gt 65535) { throw 'Invalid handshake.' }
    $base = 'http://127.0.0.1:' + $hello.port
    $health = $client.GetStringAsync("$base/api/health").GetAwaiter().GetResult() | ConvertFrom-Json
    foreach ($name in 'pid','port','protocol_version','project_id','mode') {
        if ($health.$name -ne $hello.$name) { throw "Health mismatch for $name." }
    }
    $html = $client.GetStringAsync("$base/").GetAwaiter().GetResult()
    if (!$html.Contains('localizer-dashboard-i18n') -or !$html.Contains('localizer-dashboard-workflow-ux')) {
        throw 'Missing Dashboard assets.'
    }
    $overview = $client.GetStringAsync("$base/api/overview").GetAwaiter().GetResult() | ConvertFrom-Json
    if ($overview.project.id -ne 'example-game') { throw 'Wrong project.' }
    $runs = $client.GetStringAsync("$base/api/runs").GetAwaiter().GetResult() | ConvertFrom-Json
    if ($null -eq $runs.runs) { throw 'Missing run list.' }
    if (!$runs.suggested_version) { throw 'Missing suggested game version.' }
    $profiles = $client.GetStringAsync("$base/api/task-profiles").GetAwaiter().GetResult() | ConvertFrom-Json
    if ($profiles.enabled -ne $false -or $profiles.read_only_reason -ne 'desktop') { throw 'Wrong access mode.' }
    $client.DefaultRequestHeaders.Add('X-Localizer-Action','1')
    $body = New-Object Net.Http.StringContent('{}', [Text.Encoding]::UTF8, 'application/json')
    try {
        $response = $client.PostAsync("$base/api/task-profiles",$body).GetAwaiter().GetResult()
        try {
            if ([int]$response.StatusCode -ne 405) { throw 'Write request was not rejected.' }
        } finally { $response.Dispose() }
    } finally { $body.Dispose() }

    $runtimeRoot = (Split-Path -Parent $exe) + '\'
    $libraries = @($process.Modules | Where-Object { $_.ModuleName -match '^python.*\.dll$' })
    if (!$libraries -or @($libraries | Where-Object {
        !$_.FileName.StartsWith($runtimeRoot,[StringComparison]::OrdinalIgnoreCase)
    }).Count) { throw 'Python runtime DLL did not come from the bundle.' }
    $tail = $process.StandardOutput.ReadToEndAsync()
    $process.StandardInput.Close()
    if (!$process.WaitForExit(8000)) { throw 'Service did not exit after supervisor EOF.' }
    if ($process.ExitCode -ne 0 -or $tail.Result -or $errors.Result) { throw 'Unexpected exit or output.' }
    $socket = New-Object Net.Sockets.TcpClient
    try {
        try { $socket.Connect('127.0.0.1',[int]$hello.port) } catch [Net.Sockets.SocketException] {}
        if ($socket.Connected) { throw 'Loopback port still accepts connections after exit.' }
    } finally { $socket.Dispose() }
    [PSCustomObject]@{
        project = $hello.project_id; protocol = $hello.protocol_version; mode = $hello.mode
        runtime = @($libraries | ForEach-Object { $_.ModuleName }); writeStatus = 405
        cleanHostCheck = [bool]$RequireNoHostPython; portReleased = $true
    } | ConvertTo-Json -Compress
} finally {
    if (!$process.HasExited) {
        $process.StandardInput.Close()
        if (!$process.WaitForExit(8000)) { $process.Kill(); $process.WaitForExit() }
    }
    $process.Dispose()
    $client.Dispose()
}
