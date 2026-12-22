@echo off
setlocal
set "PYTHONUTF8=1"
set "VP_PY=C:\Users\tiko_\AppData\Local\Python\pythoncore-3.14-64\python.exe"
if not exist "%VP_PY%" set "VP_PY=python"
if exist "C:\Users\tiko_\AppData\Local\Programs\VoicePlayer\versions\1.2.7\vp_say.py" (
    "%VP_PY%" "C:\Users\tiko_\AppData\Local\Programs\VoicePlayer\versions\1.2.7\vp_say.py" %*
    exit /b %ERRORLEVEL%
)
"%VP_PY%" "%~dp0vp_say.py" %*
