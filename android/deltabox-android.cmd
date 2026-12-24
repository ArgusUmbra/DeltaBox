@echo off
rem Delta Box Android build on the Windows workstation: bounded and C:-guarded (android\tools\guarded_build.py).
rem It does not use the Android recording drive or the E: evidence backup, and changes no system-wide setting.
rem Usage: deltabox-android.cmd <gradle tasks...>      e.g.  deltabox-android.cmd testDebugUnitTest assembleDebug
setlocal
set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0tools\guarded_build.py" %*
exit /b %ERRORLEVEL%
