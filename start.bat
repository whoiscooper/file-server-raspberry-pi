@echo off
rem ============================================================
rem  Pi File Server - Windows launcher
rem  Creates a local venv inside this folder (nothing global),
rem  installs dependencies, then starts the server.
rem ============================================================
cd /d "%~dp0"

if not exist config.py (
  echo config.py not found - creating it from config.example.py...
  copy config.example.py config.py >nul
  echo ^*^* Edit config.py, then run:  python add_user.py admin yourpassword --root . --admin
)

if not exist .venv (
  echo Creating virtual environment...
  py -3 -m venv .venv || python -m venv .venv || (echo Python 3 not found. Install it from https://python.org & pause & exit /b 1)
)

call .venv\Scripts\activate.bat
pip install -q -r requirements.txt || (echo Dependency install failed & pause & exit /b 1)

echo.
echo  Starting server...
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr /c:"IPv4"') do echo  LAN URL: http:%%a:%PORT%
echo  Local URL: http://127.0.0.1:8000
echo.
python app.py
pause
