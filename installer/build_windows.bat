@echo off
rem Builds dist\ITVR-Backups-Setup-<version>.exe. Run on Windows with Python and Inno Setup (iscc) installed.
cd /d "%~dp0.."
python -m venv build\venv || exit /b 1
build\venv\Scripts\pip install -q -r requirements.txt pyinstaller || exit /b 1
build\venv\Scripts\pyinstaller --noconfirm --distpath dist --workpath build\pyi itvr-backups.spec || exit /b 1
for /f %%v in ('python installer\version.py') do set ITVR_VERSION=%%v
if "%ITVR_VERSION%"=="" (echo Could not read APP_VERSION & exit /b 1)
echo Version: %ITVR_VERSION%
iscc /DAppVer=%ITVR_VERSION% installer\windows\itvr-backups.iss
