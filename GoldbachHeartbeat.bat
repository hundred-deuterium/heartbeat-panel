@echo off
set "EXE=%~dp0dist\GoldbachHeartbeat.exe"
if exist "%EXE%" (
  start "" "%EXE%"
) else (
  start "" wscript "%~dp0start_panel.vbs"
)
exit /b
