@echo off
rem Đóng gói pal_tool.py (kèm mod PalMapSync) thành dist\PalTool.exe
chcp 65001 >nul
set "DIR=%~dp0"
set "PY=%DIR%.venv-build\Scripts\python.exe"
if not exist "%PY%" (
  echo Dang tao moi truong build lan dau...
  py -m venv "%DIR%.venv-build" || goto :err
  "%PY%" -m pip install -q pyooz pyinstaller || goto :err
)
"%PY%" -m PyInstaller --onefile --console --name PalTool ^
  --hidden-import ooz --collect-binaries ooz ^
  --add-data "%DIR%mod;mod" ^
  --workpath "%DIR%build" --specpath "%DIR%build" --distpath "%DIR%dist" ^
  --noconfirm "%DIR%pal_tool.py" || goto :err
echo.
echo Xong: %DIR%dist\PalTool.exe
pause
exit /b

:err
echo Loi khi build.
pause
