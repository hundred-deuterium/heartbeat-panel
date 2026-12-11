@echo off
cd /d "%~dp0"
rem 从 PATH 里找 python，不写死用户名/绝对路径；如需指定版本可改成你自己的解释器。
set "PY=python"
where python >nul 2>&1 || set "PY=py -3"
%PY% -m pip install pyinstaller pystray pillow pywin32 >nul 2>&1
%PY% -m PyInstaller -F -w -n GoldbachHeartbeat --collect-all pystray --hidden-import PIL.Image --hidden-import PIL.ImageDraw heartbeat_panel.py
pause
