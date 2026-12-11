@echo off
rem OmniRouteService menu. The service runs from docker-compose.yml on the ZimaOS server; this folder is copied there.
cd /d "%~dp0"
set HOST=lex@scutiserver1.local
set DEST=/media/ZimaOS-HD/Apps/ModelEngines
if /i "%~1"=="deploy" goto deploy
if /i "%~1"=="pull" goto pull
if /i "%~1"=="push" goto push
if /i "%~1"=="test" goto test
if /i "%~1"=="weekly" goto weekly
if /i "%~1"=="score" goto score

:menu
echo.
echo OmniRouteService
echo.
echo   1  Deploy ^(copy this folder to the server, starts nothing^)
echo   2  Pull models to _omniroute_models.csv
echo   3  Push combos from _omniroute_models.csv
echo   4  Test combo models to _omniroute_tests.csv
echo   5  Weekly: pull, test, push working models
echo   6  Score sources from the last test log
echo   Q  Quit
echo.
choice /c 123456Q /n /m "What do you want to do? "
if errorlevel 7 exit /b 0
if errorlevel 6 goto score
if errorlevel 5 goto weekly
if errorlevel 4 goto test
if errorlevel 3 goto push
if errorlevel 2 goto pull

:deploy
cd /d "%~dp0.."
echo Copying OmniRouteService to %HOST%:%DEST% ...
ssh %HOST% "mkdir -p %DEST%" || goto fail
scp -r OmniRouteService %HOST%:%DEST%/ || goto fail

echo Done.
pause
exit /b 0

:pull
uv run --no-project tools\combos.py pull
pause
exit /b %errorlevel%

:test
uv run --no-project tools\combos.py test
pause
exit /b %errorlevel%

:weekly
uv run --no-project tools\combos.py weekly
pause
exit /b %errorlevel%

:score
uv run --no-project tools\combos.py score
pause
exit /b %errorlevel%

:push
uv run --no-project tools\combos.py push
pause
exit /b %errorlevel%

:fail
echo Copy failed.
pause
exit /b 1
