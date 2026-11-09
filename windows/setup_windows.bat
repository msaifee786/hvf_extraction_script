@echo off
REM ===========================================================================
REM  One-time setup for HVF Extraction on Windows.
REM  Requires Miniconda or Anaconda: https://docs.anaconda.com/miniconda/
REM  Creates a conda environment "hvf_env" with Python, Tesseract OCR and all
REM  dependencies, then installs this package into it.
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
    echo.
    echo Conda was not found. Please install Miniconda first:
    echo     https://docs.anaconda.com/miniconda/
    echo then run this script again.
    pause
    exit /b 1
)

echo.
echo === Creating conda environment "%ENV_NAME%" (Python + Tesseract OCR) ===
call conda create -y -n %ENV_NAME% -c conda-forge python=3.11 tesserocr tesseract numpy opencv pydicom pillow regex boto3 pip
if errorlevel 1 (
    echo Environment creation failed. If "%ENV_NAME%" already exists, run:
    echo     conda env remove -n %ENV_NAME%
    echo and try again.
    pause
    exit /b 1
)

echo.
echo === Installing hvf_extraction_script ===
call conda run -n %ENV_NAME% python -m pip install fuzzywuzzy fuzzysearch python-levenshtein typed-argument-parser
call conda run -n %ENV_NAME% python -m pip install --no-deps -e .
if errorlevel 1 (
    echo Package install failed.
    pause
    exit /b 1
)

echo.
echo === Setup complete ===
echo Double-click windows\Launch_HVF_Extraction.bat to start the app.
pause
