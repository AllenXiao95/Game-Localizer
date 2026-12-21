@echo off
setlocal DisableDelayedExpansion
set "project=%~dp0projects\example\project.yaml"
if not "%~1"=="" set "project=%~f1"
"%~dp0localizer-sidecar\localizer-sidecar.exe" desktop-server --config "%project%" --open-browser
if errorlevel 1 (
    pause
    exit /b 1
)
