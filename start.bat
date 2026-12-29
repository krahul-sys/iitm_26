@echo off
rem Opens the live demo console. Needs Python 3.10 or newer, nothing else.
cd /d "%~dp0"
where py >nul 2>nul && (py -3 -m rca_agent %*) || (python -m rca_agent %*)
if errorlevel 1 pause
