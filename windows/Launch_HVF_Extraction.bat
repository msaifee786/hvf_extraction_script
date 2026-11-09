@echo off
REM ===========================================================================
REM  Double-click to launch the HVF Extraction app.
REM  Run setup_windows.bat once first.
REM ===========================================================================
setlocal
set ENV_NAME=hvf_env
cd /d "%~dp0.."

where conda >nul 2>nul
if errorlevel 1 (
    if exist "%USERPROFILE%\miniconda3\condabin\conda.bat" set "PATH=%USERPROFILE%\miniconda3\condabin;%PATH%"
    if exist "%USERPROFILE%\anaconda3\condabin\conda.bat" set "PATH=%USERPROFILE%\anaconda3\condabin;%PATH%"
    if exist "%ProgramData%\miniconda3\condabin\conda.bat" set "PATH=%ProgramData%\miniconda3\condabin;%PATH%"
    if exist "%ProgramData%\anaconda3\condabin\conda.bat" set "PATH=%ProgramData%\anaconda3\condabin;%PATH%"
)

where conda >nul 2>nul
if errorlevel 1 (
    REM No conda: fall back to whatever Python is on PATH
    start "" pythonw hvf_gui.py
    exit /b
)

REM Activate the env so Tesseract's DLLs and language data are found, then
REM start the GUI without leaving a console window open.
call conda activate %ENV_NAME%
if errorlevel 1 (
    echo Could not activate conda environment "%ENV_NAME%". Run windows\setup_windows.bat first.
    pause
    exit /b 1
)
start "" pythonw hvf_gui.py
