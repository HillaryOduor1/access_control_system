@echo off
setlocal enabledelayedexpansion

echo ========================================
echo Building Access Control Installer Suite
echo ========================================

:: Check if we're in the right directory
if not exist "main.spec" (
    echo Error: main.spec not found!
    echo Please run this script from the desktop_app directory.
    pause
    exit /b 1
)

echo.
echo Current directory: %CD%

:: Step 1: Clean previous builds with force
echo.
echo [1/5] Cleaning previous builds...

:: Kill any running instances
taskkill /f /im Access_Control_System.exe 2>nul
taskkill /f /im python.exe 2>nul
timeout /t 2 /nobreak >nul

:: Remove dist folder
if exist "dist" (
    echo Removing dist folder...
    rmdir /s /q "dist" 2>nul
    if exist "dist" (
        powershell -Command "Remove-Item -Path 'dist' -Recurse -Force -ErrorAction SilentlyContinue" 2>nul
    )
)

:: Remove build folder
if exist "build" (
    echo Removing build folder...
    rmdir /s /q "build" 2>nul
    if exist "build" (
        powershell -Command "Remove-Item -Path 'build' -Recurse -Force -ErrorAction SilentlyContinue" 2>nul
    )
)

:: Remove previous installers
if exist "installer" (
    echo Removing previous installer files...
    del /q "installer\*.exe" 2>nul
)

:: Step 2: Check Python and PyInstaller
echo.
echo [2/5] Checking Python environment and PyInstaller...
python --version >nul 2>&1
if errorlevel 1 (
    echo Python not found! Please install Python and add it to PATH.
    pause
    exit /b 1
)

pyinstaller --version >nul 2>&1
if errorlevel 1 (
    echo PyInstaller not found! Installing...
    pip install pyinstaller
    if errorlevel 1 (
        echo Failed to install PyInstaller!
        pause
        exit /b 1
    )
)

:: Step 3: Run PyInstaller
echo.
echo [3/5] Running PyInstaller - Building Application...
echo This may take a few minutes...
python -m PyInstaller main.spec --clean --noconfirm

if errorlevel 1 (
    echo.
    echo PyInstaller failed! Check the error messages above.
    pause
    exit /b 1
)

:: Check if executable was created
if not exist "dist\Access_Control_System\Access_Control_System.exe" (
    echo.
    echo Error: Executable not found!
    echo Expected: dist\Access_Control_System\Access_Control_System.exe
    pause
    exit /b 1
)
echo App built successfully: dist\Access_Control_System\Access_Control_System.exe

:: Step 4: Locate Inno Setup
echo.
echo [4/5] Locating Inno Setup...
set "INNO_PATH="
if exist "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" (
    set "INNO_PATH=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
) else if exist "C:\Program Files\Inno Setup 6\ISCC.exe" (
    set "INNO_PATH=C:\Program Files\Inno Setup 6\ISCC.exe"
) else if exist "C:\Program Files (x86)\Inno Setup 5\ISCC.exe" (
    set "INNO_PATH=C:\Program Files (x86)\Inno Setup 5\ISCC.exe"
)

if "!INNO_PATH!"=="" (
    echo.
    echo WARNING: Inno Setup not found! Skipping installer creation.
    echo Please install Inno Setup 6 from https://jrsoftware.org/isdl.php
    goto :end
)
echo Found Inno Setup at: !INNO_PATH!

:: Step 5: Build Payload and Bootstrap Installers
echo.
echo [5/5] Building Installers with Inno Setup...

:: Build Payload
if not exist "payload.iss" goto skip_payload
echo.
echo -^> Building Payload Installer...
call "!INNO_PATH!" payload.iss
if errorlevel 1 (
    echo Payload Installer build failed!
) else (
    echo Payload build successful.
)
:skip_payload

:: Build Bootstrap
if not exist "bootstrap.iss" goto skip_bootstrap
echo.
echo -^> Building Bootstrap Installer...
call "!INNO_PATH!" bootstrap.iss
if errorlevel 1 (
    echo Bootstrap Installer build failed!
) else (
    echo Bootstrap build successful.
)
:skip_bootstrap

:end
echo.
echo ========================================
echo Build Process Complete!
echo ========================================
echo Check the "installer" folder for the generated .exe files.
echo.
echo IMPORTANT NEXT STEPS FOR RELEASE:
echo 1. Upload the newly created Payload .exe to your host.
echo 2. Update the PayloadURL in bootstrap.iss with the new link.
echo 3. Run this script again to generate the final Bootstrap .exe.
echo ========================================
pause