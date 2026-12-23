@echo off
rem The memory server's front door, run natively so 8765 answers before Docker Desktop has started (see gate/gate.py).
rem Registered once with:  schtasks /Create /TN LessonsGate /SC ONLOGON /TR "%~f0" /F
rem Needs GATE_HOST_PORT=8764 in .env so the container gate publishes 8764 instead of 8765.
cd /d "%~dp0.."
set "GATE_LISTEN=8765"
set "GATE_LISTEN_HOST=127.0.0.1"
set "GATE_BACKEND_HOST=127.0.0.1"
set "GATE_BACKEND_PORT=8764"
set "GATE_HOLD_SECONDS=900"
set "GATE_LOG=%~dp0..\logs\gate-native.log"
set "GATE_MCP_CACHE=%~dp0..\logs\gate-mcp-cache.json"
set "GATE_RECOVER_DIR=%~dp0.."
set "GATE_TOKEN_FILE=%USERPROFILE%\.memex\token"
rem pythonw runs a supervisor that restarts the gate whenever it exits (gate.py supervise())
set "GATE_SUPERVISE=1"
rem /normal: a task made by schtasks alone runs below normal, and on a busy machine that starves the gate
start "" /normal pythonw "%~dp0..\gate\gate.py"
