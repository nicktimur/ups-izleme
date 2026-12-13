@echo off
chcp 65001 >nul
cd /d "%~dp0"

rem --- Yonetici yetkisi yoksa iste ---
net session >nul 2>&1
if %errorlevel% neq 0 (
  echo Yonetici yetkisi isteniyor...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)

rem --- Python'u bul ---
set PY=
where py >nul 2>&1 && set PY=py
if not defined PY (
  where python >nul 2>&1 && set PY=python
)
if not defined PY (
  echo Python bulunamadi. https://www.python.org/downloads/ adresinden kurun
  echo ve kurulumda "Add python.exe to PATH" kutusunu isaretleyin.
  pause
  exit /b 1
)

rem --- pyserial yoksa kur (seri konsol icin; internet gerekir) ---
%PY% -c "import serial" >nul 2>&1
if %errorlevel% neq 0 (
  echo pyserial kuruluyor...
  %PY% -m pip install pyserial
)

%PY% galaxy_gui.py
pause
