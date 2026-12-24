@echo off
rem Delta Box Phase 1 CLI launcher (uses the project venv)
set PYTHONPATH=%~dp0src
"%~dp0.venv\Scripts\python.exe" -m deltabox.cli %*
