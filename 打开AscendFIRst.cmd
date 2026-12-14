@echo off
setlocal
set "PYTHONIOENCODING=utf-8"
pushd "%~dp0" || exit /b 1
set "ascendfirst_args="
if defined ASCENDFIRST_PYTHON (
    "%ASCENDFIRST_PYTHON%" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
    if not errorlevel 1 (
        set "ascendfirst_python=%ASCENDFIRST_PYTHON%"
        goto launch
    )
)
py -3.14 -c "import sys" >nul 2>&1
if not errorlevel 1 (
    set "ascendfirst_python=py"
    set "ascendfirst_args=-3.14"
    goto launch
)
if exist "runtime\python\python.exe" (
    "runtime\python\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
    if not errorlevel 1 (
        set "ascendfirst_python=%CD%\runtime\python\python.exe"
        goto launch
    )
)
for %%V in (3.12 3.13 3.11 3.10) do (
    py -%%V -c "import sys" >nul 2>&1 && (
        set "ascendfirst_python=py"
        set "ascendfirst_args=-%%V"
        goto launch
    )
)
for %%P in (python python3) do (
    %%P -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && (
        set "ascendfirst_python=%%P"
        goto launch
    )
)
echo AscendFIRst requires Python 3.10 or newer. Install Python 3.14 or set ASCENDFIRST_PYTHON.
pause
popd
exit /b 1
:launch
"%ascendfirst_python%" %ascendfirst_args% -X utf8 -B workspace.py %*
set "workspace_result=%errorlevel%"
if not "%workspace_result%"=="0" pause
popd
exit /b %workspace_result%
