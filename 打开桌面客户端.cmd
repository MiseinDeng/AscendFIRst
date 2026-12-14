@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "ASCENDFIRST_ROOT=%CD%"
if exist "desktop\src-tauri\target\release\ascendfirst-desktop.exe" (
    start "" "desktop\src-tauri\target\release\ascendfirst-desktop.exe"
    popd
    exit /b 0
)
if exist "desktop\src-tauri\target\debug\ascendfirst-desktop.exe" (
    start "" "desktop\src-tauri\target\debug\ascendfirst-desktop.exe"
    popd
    exit /b 0
)
echo AscendFIRst desktop binary not found.
echo Run: cd desktop\src-tauri ^&^& cargo build --release
pause
popd
exit /b 1
