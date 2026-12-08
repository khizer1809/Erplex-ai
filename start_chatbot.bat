@echo off
rem Starts the chatbot backend for this computer only. Do not open it to the network without HTTPS:
rem users type their ERP password into it.
cd /d "%~dp0"
echo Chatbot backend starting on port 8008, wait for "Uvicorn running" (about a minute) ... (close this window to stop it)
python -m uvicorn server:app --host 127.0.0.1 --port 8008
pause
