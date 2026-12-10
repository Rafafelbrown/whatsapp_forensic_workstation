#Requires -Version 5.1
$ErrorActionPreference = "Stop"

[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $AppDir

$VenvDir = Join-Path $AppDir ".venv_win"
$VenvPy  = Join-Path $VenvDir "Scripts\python.exe"

if (-not (Test-Path $VenvPy)) {
    Write-Host "=================================================================" -ForegroundColor Cyan
    Write-Host " WhatsApp Forensic SQLite & Media Workstation (Windows Setup)" -ForegroundColor Cyan
    Write-Host " Criador / Autor: Rafael Brown" -ForegroundColor Cyan
    Write-Host "=================================================================" -ForegroundColor Cyan
    Write-Host ""

    $SysPy = $null
    $SysPyArgs = @()

    if (Get-Command py -ErrorAction SilentlyContinue) {
        try {
            & py -3 -c "import sys; assert sys.version_info >= (3, 9)" 2>$null
            if ($LASTEXITCODE -eq 0) { $SysPy = "py"; $SysPyArgs = @("-3") }
        } catch {}
    }
    if (-not $SysPy -and (Get-Command python -ErrorAction SilentlyContinue)) {
        try {
            & python -c "import sys; assert sys.version_info >= (3, 9)" 2>$null
            if ($LASTEXITCODE -eq 0) { $SysPy = "python" }
        } catch {}
    }

    if (-not $SysPy) {
        Write-Host "[ERRO] Python 3.9+ nao encontrado no PATH." -ForegroundColor Red
        Write-Host "Baixe em: https://www.python.org/downloads/windows/ (marque 'Add python.exe to PATH')." -ForegroundColor Yellow
        exit 1
    }

    Write-Host "[1/2] Criando ambiente virtual isolado para Windows (.venv_win)..." -ForegroundColor Green
    & $SysPy @SysPyArgs -m venv $VenvDir

    Write-Host "[2/2] Instalando dependencias (FastAPI, Uvicorn, Pydantic, Pillow)..." -ForegroundColor Green
    & $VenvPy -m pip install --upgrade pip | Out-Null
    & $VenvPy -m pip install -r (Join-Path $AppDir "requirements.txt")
}

& $VenvPy (Join-Path $AppDir "app.py") @args
exit $LASTEXITCODE
