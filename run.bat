@echo off
setlocal EnableExtensions

chcp 65001 >nul 2>&1
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
cd /d "%APP_DIR%"

set "VENV_DIR=%APP_DIR%\.venv_win"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"

if exist "%VENV_PY%" goto :run_app

echo =================================================================
echo  WhatsApp Forensic SQLite ^& Media Workstation (Windows Setup)
echo  Criador / Autor: Rafael Brown
echo =================================================================
echo.

set "SYS_PY="
where py >nul 2>&1
if %errorlevel%==0 (
    py -3 -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
    if %errorlevel%==0 set "SYS_PY=py -3"
)

if not defined SYS_PY (
    where python >nul 2>&1
    if %errorlevel%==0 (
        python -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
        if %errorlevel%==0 set "SYS_PY=python"
    )
)

if not defined SYS_PY (
    where python3 >nul 2>&1
    if %errorlevel%==0 (
        python3 -c "import sys; assert sys.version_info >= (3, 9)" >nul 2>&1
        if %errorlevel%==0 set "SYS_PY=python3"
    )
)

if not defined SYS_PY (
    echo [ERRO] Python 3.9 ou superior nao encontrado no Windows.
    echo.
    echo Instale o Python em https://www.python.org/downloads/windows/
    echo IMPORTANTE: Na instalacao, marque a opcao "Add python.exe to PATH".
    echo.
    pause
    exit /b 1
)

echo [1/2] Criando ambiente virtual isolado para Windows (.venv_win)...
%SYS_PY% -m venv "%VENV_DIR%"
if errorlevel 1 (
    echo [ERRO] Falha ao criar o ambiente virtual em "%VENV_DIR%".
    pause
    exit /b 1
)

echo [2/2] Instalando dependencias (FastAPI, Uvicorn, Pydantic, Pillow)...
"%VENV_PY%" -m pip install --upgrade pip >nul 2>&1
"%VENV_PY%" -m pip install -r "%APP_DIR%\requirements.txt"
if errorlevel 1 (
    echo [ERRO] Falha ao instalar dependencias. Verifique sua conexao com a internet.
    pause
    exit /b 1
)

echo.
echo [OK] Ambiente Windows pronto! Iniciando a ferramenta...
echo.

:run_app
"%VENV_PY%" "%APP_DIR%\app.py" %*
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" (
    echo.
    echo [AVISO] O programa foi encerrado com codigo %EXIT_CODE%.
    pause
)
exit /b %EXIT_CODE%
