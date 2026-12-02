@echo off
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (
    python -m frame_cadence
) else (
    py -3 -m frame_cadence
)
if errorlevel 1 pause

