@echo off
rem OmniRouteService menu. The service runs from docker-compose.yml on the ZimaOS server; this folder is copied there.
cd /d "%~dp0"
set HOST=lex@scutiserver1.local
set DEST=/media/ZimaOS-HD/Apps/ModelEngines
if /i "%~1"=="deploy" goto deploy
if /i "%~1"=="weekly" goto weekly

:menu
echo.
echo OmniRouteService
echo.
echo   1  Deploy ^(copy this folder to the server, starts nothing^)
echo   2  Weekly benchmark and adjustments
echo   Q  Quit
echo.
choice /c 12Q /n /m "What do you want to do? "
if errorlevel 3 exit /b 0
if errorlevel 2 goto weekly

:deploy
cd /d "%~dp0.."
echo Copying OmniRouteService to %HOST%:%DEST% ...
ssh %HOST% "mkdir -p %DEST%" || goto fail
scp -r OmniRouteService %HOST%:%DEST%/ || goto fail

echo Done.
pause
exit /b 0

:weekly
uv run --no-project tools\combos.py weekly
pause
exit /b %errorlevel%

:fail
echo Copy failed.
pause
exit /b 1
