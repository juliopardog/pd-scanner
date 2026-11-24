@echo off
rem Runs the scanner from its own folder. Extra arguments pass through, e.g.:
rem   run-scanner.cmd run --api
rem   run-scanner.cmd run --api --digest
rem   run-scanner.cmd serve
cd /d "%~dp0"
if not exist logs mkdir logs
".venv\Scripts\python.exe" -m scanner %* >> "logs\scanner.log" 2>&1
