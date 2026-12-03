@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo HATA: Python bulunamadi.
    echo Python 3.10 veya uzeri kurup kurulumda "Add Python to PATH" secenegini isaretleyin.
    pause
    exit /b 1
)

python -c "import playwright, telegram" >nul 2>&1
if errorlevel 1 (
    echo Gerekli Python paketleri kuruluyor...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo HATA: Paket kurulumu tamamlanamadi. Internet baglantinizi kontrol edip tekrar deneyin.
        pause
        exit /b 1
    )
)

set AG_BRIDGE_LOOP=1

powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%%'\" | Where-Object { $_.CommandLine -like '*bridge.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"

:loop
python bridge.py
if %ERRORLEVEL% EQU 42 (
    echo Kopru yeniden baslatiliyor...
    timeout /t 1 /nobreak >nul
    goto loop
)

if not %ERRORLEVEL% EQU 0 (
    echo.
    echo Kopru bir hata ile durdu. Yukaridaki mesaji kontrol edebilirsiniz.
    pause
)
