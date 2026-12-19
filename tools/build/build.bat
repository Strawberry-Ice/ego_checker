@echo off
REM ============================================================
REM  Data Analysis Tool - Windows packaging (PyInstaller onefile)
REM  Keep this file ASCII-only: cmd.exe parses it with the console
REM  code page (GBK on zh-CN), so non-ASCII text may break parsing.
REM ============================================================
cd /d "%~dp0..\.."
set "TOOLBOX_BUILD_IDENTITY="
for /f "delims=" %%I in ('python -B tools\build\identity.py') do set "TOOLBOX_BUILD_IDENTITY=%%I"
if not defined TOOLBOX_BUILD_IDENTITY exit /b 1

REM ffmpeg.exe must exist in the repository root: the spec only bundles it
REM when present, otherwise the package silently loses video duration and
REM frame capture. Restore it from the shared cache when missing.
if not exist "ffmpeg.exe" (
    if exist ".cache\windows-dependencies\ffmpeg.exe" (
        echo [0/3] Copy ffmpeg.exe from .cache\windows-dependencies ...
        copy /y ".cache\windows-dependencies\ffmpeg.exe" "ffmpeg.exe" >nul
        if errorlevel 1 (
            echo ERROR: failed to copy ffmpeg.exe
            exit /b 1
        )
    ) else (
        echo ERROR: ffmpeg.exe is missing and no cache found in .cache\windows-dependencies.
        echo        Provide ffmpeg.exe in the repository root, or use the tools\windows build chain.
        exit /b 1
    )
)

echo [1/3] Cleaning previous delivery ...
python tools\build\metrics.py clean-delivery
if errorlevel 1 exit /b 1
if exist "build\windows\batch-package" rmdir /s /q "build\windows\batch-package"

echo [2/3] Running PyInstaller ...
pyinstaller --noconfirm --clean --distpath "build\windows\batch-package" "tools\build\ego_checker.spec"
if errorlevel 1 exit /b 1

echo [3/3] Publishing delivery directory and ZIP ...
python -B tools\build\identity.py verify
if errorlevel 1 exit /b 1
python tools\build\metrics.py publish-delivery windows "build\windows\batch-package"
if errorlevel 1 exit /b 1
echo Done: install\EGOChecker and versioned win_x64 ZIP under install\
