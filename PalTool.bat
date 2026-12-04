@echo off
chcp 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "DIR=%~dp0"
set "PY=%DIR%.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Dang cai dat lan dau...
  py -m venv "%DIR%.venv" || goto :err
)
rem Chi can 1 thu vien: pyooz (giai nen save), co ban dung san cho Windows 64-bit, khong can trinh bien dich.
"%PY%" -c "import ooz" 2>nul || (
  echo Dang cai thu vien doc save...
  "%PY%" -m pip install -q pyooz || goto :err
)
"%PY%" -I "%DIR%pal_tool.py" %*
pause
exit /b

:err
echo Loi cai dat. Can cai Python 3.8 tro len, ban 64-bit (python.org) va ket noi mang.
pause
