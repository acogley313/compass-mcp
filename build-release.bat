@echo off
REM Create a release zip file (flat structure), excluding credentials and build artifacts
REM Usage: build-release.bat [version]
REM Example: build-release.bat 2.0.0
REM
REM Creates a flat zip structure for easy unzipping directly into existing installation:
REM   server.py
REM   compass_client.py
REM   exporter.py
REM   [etc - no root folder]

setlocal enabledelayedexpansion

set VERSION=%1
if "%VERSION%"=="" set VERSION=development

set RELEASE_NAME=compass-mcp-%VERSION%
set RELEASE_ZIP=%RELEASE_NAME%.zip
set DIST_DIR=dist

REM Create dist folder if it doesn't exist
if not exist "%DIST_DIR%" mkdir "%DIST_DIR%"

echo Creating release: %RELEASE_NAME%

REM git archive packages only committed files, so credentials (*.ionapi), .venv
REM and other untracked files can never end up in the zip.
where git >nul 2>nul
if errorlevel 1 (
    echo ERROR: git not found. Install Git for Windows and try again.
    exit /b 1
)

echo Creating zip archive ^(flat structure^)...
git archive --format=zip --output="%DIST_DIR%\%RELEASE_ZIP%" HEAD
if errorlevel 1 (
    echo ERROR: Failed to create zip file
    exit /b 1
)

echo.
echo Release created: %DIST_DIR%\%RELEASE_ZIP%
dir "%DIST_DIR%\%RELEASE_ZIP%"
echo.
echo Next steps:
echo   1. Review the zip file: %DIST_DIR%\%RELEASE_ZIP%
echo   2. Create a GitHub Release and upload the zip
echo   3. Share the download link with users
echo.
echo Users can extract with:
echo   tar -xf %RELEASE_ZIP% -C %%USERPROFILE%%\compass-mcp
echo   or unzip %RELEASE_ZIP% -d %%USERPROFILE%%\compass-mcp

endlocal
