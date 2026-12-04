@echo off
rem Builds dist\ITVR-Backups-Setup-<version>.exe. Run on Windows with Python and Inno Setup (iscc) installed.
cd /d "%~dp0.."
python -m venv build\venv || exit /b 1
build\venv\Scripts\pip install -q -r requirements.txt pyinstaller || exit /b 1
build\venv\Scripts\pyinstaller --noconfirm --distpath dist --workpath build\pyi itvr-backups.spec || exit /b 1
for /f "tokens=2 delims==" %%v in ('findstr /r /c:"^APP_VERSION *=" app.py') do set ITVR_VERSION=%%~v
set ITVR_VERSION=%ITVR_VERSION: =%
set ITVR_VERSION=%ITVR_VERSION:"=%
iscc installer\windows\itvr-backups.iss
