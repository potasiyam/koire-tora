@echo off
rem koire-tora - start the local server on 127.0.0.1:8765
setlocal
cd /d "%~dp0"
if not exist data mkdir data
python -m uvicorn app:app --host 127.0.0.1 --port 8765
endlocal
