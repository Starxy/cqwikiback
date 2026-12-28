@echo off
setlocal
pushd "%~dp0"
set "PYTHONUTF8=1"
where uv >nul 2>&1
if errorlevel 1 (
    echo Please install uv or refer to README.md for Python dependencies.
    popd
    pause
    exit /b 2
)
set "PACKAGE="
if exist "..\CQ-Wiki-current.zip" if exist "..\CQ-Wiki-current.zip.sha256" set "PACKAGE=--zip"
uv run --script sync.py --apply "..\CQ-Wiki-delta.zip" %PACKAGE%
set "CODE=%ERRORLEVEL%"
if "%CODE%"=="0" if "%~1"=="" if exist "..\CQ-Wiki-current\changes.html" start "" "..\CQ-Wiki-current\changes.html"
popd
if "%~1"=="" pause
exit /b %CODE%
