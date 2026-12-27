@echo off
chcp 65001 >nul 2>&1
setlocal
set PYTHONDONTWRITEBYTECODE=1
rem Работаем всегда в папке чита, откуда бы батник ни запустили:
rem output/ и cs2-dumper.exe должны находиться рядом с main.py, а не в cwd.
cd /d "%~dp0"

rem --- Выбор интерпретатора: сначала .venv, иначе PATH ---
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY (
    for /f "delims=" %%i in ('where python 2^>nul') do if not defined PY set "PY=%%i"
)
if not defined PY (
    echo [ошибка] Python не найден. Запустите setup.bat.
    pause
    exit /b 1
)

rem --- Проверка зависимостей ---
"%PY%" -c "import pyMeow, dearpygui, PIL, win32api, keyboard, zstandard" >nul 2>&1
if errorlevel 1 (
    echo [ошибка] Зависимости не установлены. Запустите setup.bat, затем meow.bat.
    pause
    exit /b 1
)

rem Дамп снимаем копией дампера из %TEMP% и не удаляем старый output\ заранее:
rem из C:\opencode cs2-dumper.exe не видит процессы, а rmdir + неудачный дамп
rem оставлял чита без output\ (ломались ESP/ноускоп/снятие черноты скопа).
set "DUMP_TMP=%TEMP%\neron_cat_dumper"
if exist "%~dp0cs2-dumper.exe" (
    if not exist "%DUMP_TMP%" mkdir "%DUMP_TMP%" >nul 2>&1
    copy /y "%~dp0cs2-dumper.exe" "%DUMP_TMP%\cs2-dumper.exe" >nul 2>&1
    if exist "%DUMP_TMP%\out" rmdir /s /q "%DUMP_TMP%\out" >nul 2>&1
    "%DUMP_TMP%\cs2-dumper.exe" -f json --no-log-file -o "%DUMP_TMP%\out" >nul 2>&1
    if exist "%DUMP_TMP%\out\info.json" (
        if not exist "%~dp0output" mkdir "%~dp0output" >nul 2>&1
        copy /y "%DUMP_TMP%\out\*.json" "%~dp0output\" >nul 2>&1
    )
) else (
    echo [предупреждение] cs2-dumper.exe не найден. Запустите setup.bat.
)
"%PY%" "%~dp0main.py"
rem pause убран: после штатного выхода main.py окно консоли висело с
rem приглашением «нажмите любую клавишу», и такие мёртвые окна копились
rem (2026-12-12 пользователь нашёл 3). Падение чита по-прежнему видно:
rem pause остаётся только при ненулевом коде возврата.
if errorlevel 1 pause
endlocal
