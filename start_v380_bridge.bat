@echo off
setlocal EnableExtensions
title ChickenSee — V380 RTSP Bridge

cd /d "%~dp0"
set "EXE=%~dp0tools\v380decoder-bin\V380Decoder.exe"

if not exist "%EXE%" (
    echo [ERROR] %EXE% not found.
    pause
    exit /b 1
)

if not exist "%~dp0.env" (
    echo [ERROR] .env not found.
    pause
    exit /b 1
)

set "V380_DEVICE_ID="
set "V380_IP="
set "V380_USER=admin"
set "V380_PASSWORD="
set "V380_BRIDGE_QUALITY=hd"
set "V380_VIEW=bottom"
set "V380_BRIDGE_MAX_WIDTH=1280"
set "V380_BRIDGE_RTSP_PORT=8554"
set "V380_BRIDGE_HTTP_PORT=8088"

for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
    set "K=%%~A"
    set "V=%%~B"
    if /i "%%~A"=="V380_DEVICE_ID" set "V380_DEVICE_ID=%%~B"
    if /i "%%~A"=="V380_IP" set "V380_IP=%%~B"
    if /i "%%~A"=="V380_USER" set "V380_USER=%%~B"
    if /i "%%~A"=="V380_PASSWORD" set "V380_PASSWORD=%%~B"
    if /i "%%~A"=="V380_BRIDGE_QUALITY" set "V380_BRIDGE_QUALITY=%%~B"
    if /i "%%~A"=="V380_VIEW" set "V380_VIEW=%%~B"
    if /i "%%~A"=="V380_BRIDGE_MAX_WIDTH" set "V380_BRIDGE_MAX_WIDTH=%%~B"
    if /i "%%~A"=="V380_BRIDGE_RTSP_PORT" set "V380_BRIDGE_RTSP_PORT=%%~B"
    if /i "%%~A"=="V380_BRIDGE_HTTP_PORT" set "V380_BRIDGE_HTTP_PORT=%%~B"
)

if "%V380_DEVICE_ID%"=="" (
    echo [ERROR] Set V380_DEVICE_ID in .env first.
    pause
    exit /b 1
)

echo Starting V380Decoder for ID=%V380_DEVICE_ID% (%V380_IP%)...
echo   RTSP  : rtsp://127.0.0.1:%V380_BRIDGE_RTSP_PORT%/live
echo   WebUI : http://127.0.0.1:%V380_BRIDGE_HTTP_PORT%
echo.

"%EXE%" --id "%V380_DEVICE_ID%" --username "%V380_USER%" --password "%V380_PASSWORD%" --ip "%V380_IP%" --port 8800 --source lan --output rtsp --quality "%V380_BRIDGE_QUALITY%" --crop "%V380_VIEW%" --max-width "%V380_BRIDGE_MAX_WIDTH%" --rtsp-port "%V380_BRIDGE_RTSP_PORT%" --http-port "%V380_BRIDGE_HTTP_PORT%" --enable-api --debug
pause
