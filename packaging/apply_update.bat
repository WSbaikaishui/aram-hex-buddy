@echo off
setlocal EnableExtensions
chcp 65001 >nul
REM HEX_SAFE_APPLY_UPDATE_V2

set "TARGET_PID=%~1"
set "STAGE_DIR=%~2"
set "APP_DIR=%~3"

if "%STAGE_DIR%"=="" exit /b 2
if "%APP_DIR%"=="" exit /b 2
if "%STAGE_DIR:~-1%"=="\" if not "%STAGE_DIR:~3%"=="" set "STAGE_DIR=%STAGE_DIR:~0,-1%"
if "%APP_DIR:~-1%"=="\" if not "%APP_DIR:~3%"=="" set "APP_DIR=%APP_DIR:~0,-1%"

if "%STAGE_DIR:~-1%"==":" exit /b 4
if "%STAGE_DIR:~-1%"=="\" if "%STAGE_DIR:~3%"=="" exit /b 4
if not "%STAGE_DIR:~0,2%"=="\\" goto stage_unc_ok
for /f "tokens=1,2,3 delims=\" %%A in ("%STAGE_DIR%") do if "%%C"=="" exit /b 4
:stage_unc_ok
if /I "%STAGE_DIR%"=="%APP_DIR%" exit /b 4
if /I "%STAGE_DIR%"=="%SystemRoot%" exit /b 4
if /I "%STAGE_DIR%"=="%USERPROFILE%" exit /b 4
if /I "%STAGE_DIR%"=="%ProgramFiles%" exit /b 4
if defined ProgramFiles(x86) if /I "%STAGE_DIR%"=="%ProgramFiles(x86)%" exit /b 4
if /I "%STAGE_DIR%"=="%LOCALAPPDATA%" exit /b 4
if /I "%STAGE_DIR%"=="%APPDATA%" exit /b 4
if /I "%STAGE_DIR%"=="%TEMP%" exit /b 4
if /I "%STAGE_DIR%"=="%TMP%" exit /b 4
if /I "%STAGE_DIR%"=="%PUBLIC%" exit /b 4

if not exist "%STAGE_DIR%" exit /b 3

cd /d "%TEMP%"

if "%TARGET_PID%"=="" goto wait_done
if "%TARGET_PID%"=="0" goto wait_done
set /a WAIT_COUNT=0

:wait_loop
tasklist /FI "PID eq %TARGET_PID%" /NH /FO CSV 2>nul | findstr /L /C:",\"%TARGET_PID%\"," >nul
if errorlevel 1 goto wait_done
set /a WAIT_COUNT+=1
if %WAIT_COUNT% GEQ 60 goto cleanup_fail
ping 127.0.0.1 -n 2 >nul
goto wait_loop

:wait_done
set "APP_ROBO_DST=%APP_DIR%"
set "APP_PREFIX=%APP_DIR%\"
if "%APP_DIR:~-1%"=="\" set "APP_ROBO_DST=%APP_DIR%."
if "%APP_DIR:~-1%"=="\" set "APP_PREFIX=%APP_DIR%"

if not exist "%APP_ROBO_DST%" mkdir "%APP_ROBO_DST%" >nul 2>&1

robocopy "%STAGE_DIR%" "%APP_ROBO_DST%" /E /XD _internal /XF .hex_update_stage_marker /R:5 /W:1 /NFL /NDL /NJH /NJS /NP >nul
set "RC=%ERRORLEVEL%"
if %RC% GEQ 8 goto cleanup_fail

if not exist "%STAGE_DIR%\_internal" goto skip_internal
robocopy "%STAGE_DIR%\_internal" "%APP_PREFIX%_internal" /MIR /R:5 /W:1 /NFL /NDL /NJH /NJS /NP >nul
set "RC=%ERRORLEVEL%"
if %RC% GEQ 8 goto cleanup_fail

:skip_internal
if exist "%APP_PREFIX%HexHelper.exe" (
    start "" /D "%APP_ROBO_DST%" "%APP_PREFIX%HexHelper.exe"
)

rmdir /S /Q "%STAGE_DIR%" >nul 2>&1
(goto) 2>nul & del /F /Q "%~f0" >nul 2>&1 & cmd /c exit /b 0

:cleanup_fail
rmdir /S /Q "%STAGE_DIR%" >nul 2>&1
(goto) 2>nul & del /F /Q "%~f0" >nul 2>&1 & cmd /c exit /b %RC%
