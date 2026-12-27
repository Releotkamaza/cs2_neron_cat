@echo off
chcp 65001 >nul 2>&1
setlocal
cd /d "%~dp0"

rem ============================================================================
rem  Установка pyMeow в .venv.
rem  Если архива нет локально (аргумент / папка проекта / Downloads), качает
rem  релиз 1.73.42 с GitHub в папку проекта (игнорируется .gitignore).
rem ============================================================================

set "VPY=%~dp0.venv\Scripts\python.exe"
if not exist "%VPY%" (
    echo [ошибка] .venv не найден. Сначала запустите setup.bat.
    pause
    exit /b 1
)

"%VPY%" -c "import pyMeow" >nul 2>&1
if not errorlevel 1 (
    echo pyMeow уже установлен в .venv.
    pause
    exit /b 0
)

set "ZIP="
if not "%~1"=="" if exist "%~1" set "ZIP=%~1"
if not defined ZIP (
    for /f "delims=" %%F in ('dir /b /o-d "%~dp0pyMeow*.zip" 2^>nul') do if not defined ZIP set "ZIP=%~dp0%%F"
)
if not defined ZIP (
    for /f "delims=" %%F in ('dir /b /o-d "%USERPROFILE%\Downloads\pyMeow*.zip" 2^>nul') do if not defined ZIP set "ZIP=%USERPROFILE%\Downloads\%%F"
)
if defined ZIP goto :have_zip

echo Архив pyMeow не найден локально - скачиваю 1.73.42 с GitHub ...
set "URL=https://github.com/qb-0/pyMeow/releases/download/1.73.42/pyMeow-1.73.42.zip"
set "DL=%~dp0pyMeow-1.73.42.zip"
where curl.exe >nul 2>&1
if not errorlevel 1 (
    curl.exe -L --fail --silent --show-error -o "%DL%" "%URL%"
    if errorlevel 1 if exist "%DL%" del /q "%DL%" >nul 2>&1
) else (
    certutil -urlcache -split -f "%URL%" "%DL%" >nul 2>&1
)
if exist "%DL%" set "ZIP=%DL%"

:have_zip
if not defined ZIP (
    echo.
    echo Не удалось найти или скачать pyMeow-*.zip.
    echo Скачайте zip со страницы https://github.com/qb-0/pyMeow/releases
    echo Положите его в папку проекта или в Downloads и запустите meow.bat снова.
    echo Можно перетащить zip мышкой на meow.bat.
    pause
    exit /b 1
)

echo Ставлю pyMeow из "%ZIP%"
"%VPY%" -m pip install "%ZIP%"
if errorlevel 1 (
    echo [ошибка] pip не смог установить pyMeow.
    pause
    exit /b 1
)
"%VPY%" -c "import pyMeow" >nul 2>&1
if errorlevel 1 (
    echo [ошибка] pyMeow установился, но не импортируется. Проверьте версию Python и архив.
    pause
    exit /b 1
)
echo pyMeow установлен в .venv.
pause
endlocal
exit /b 0
