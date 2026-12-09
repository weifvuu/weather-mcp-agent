@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1

if not exist ".venv\Scripts\python.exe" (
    echo Создаю окружение Python...
    call :create_venv
    if errorlevel 1 goto failed
)

".venv\Scripts\python.exe" -c "import fastapi, httpx, uvicorn, dotenv, tzdata" >nul 2>&1
if errorlevel 1 (
    echo Устанавливаю зависимости...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 goto failed
)

if not exist ".env" (
    copy ".env.example" ".env" >nul
    if errorlevel 1 goto failed
    start "" notepad.exe "%CD%\.env"
    echo Впиши ключ Groq после GROQ_API_KEY= и сохрани файл.
    echo После сохранения нажми любую клавишу в этом окне.
    pause >nul
)

".venv\Scripts\python.exe" launch.py
if errorlevel 1 goto failed
popd
exit /b 0

:create_venv
py -3 -c "import sys; sys.exit(sys.version_info[:2] < (3, 11))" >nul 2>&1
if not errorlevel 1 (
    py -3 -m venv .venv
    exit /b
)
python -c "import sys; sys.exit(sys.version_info[:2] < (3, 11))" >nul 2>&1
if not errorlevel 1 (
    python -m venv .venv
    exit /b
)
set "bundled_python=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%bundled_python%" (
    "%bundled_python%" -m venv .venv
    exit /b
)
echo Установи Python 3.11 или новее и повтори запуск.
exit /b 1

:failed
echo.
echo Запуск остановлен. Причина указана выше.
pause
popd
exit /b 1
