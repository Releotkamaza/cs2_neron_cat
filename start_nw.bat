@echo off
chcp 65001 >nul 2>&1
rem ============================================================================
rem  Тихий запуск neron_cat: БЕЗ окна консоли.
rem
rem  1) проверяет .venv и зависимости (setup.bat + meow.bat);
rem  2) пересоздаёт output\ - свежий дамп оффсетов под текущую сборку CS2
rem     (cs2-dumper.exe кладёт туда offsets.json, client_dll.json и т.д.);
rem  3) запускает main.py через pythonw.exe - интерпретатор без окна консоли.
rem
rem  Остановка: хоткей End.
rem ============================================================================
setlocal
set PYTHONDONTWRITEBYTECODE=1
cd /d "%~dp0"

rem --- Выбор интерпретатора: сначала .venv, иначе PATH ---
set "PY="
set "PYW="
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY=%~dp0.venv\Scripts\python.exe"
    if exist "%~dp0.venv\Scripts\pythonw.exe" set "PYW=%~dp0.venv\Scripts\pythonw.exe"
)
if not defined PY (
    for /f "delims=" %%i in ('where python 2^>nul') do if not defined PY set "PY=%%i"
)
if not defined PYW (
    for /f "delims=" %%i in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%i"
)
if not defined PY (
    echo [ошибка] Python не найден. Запустите setup.bat.
    pause
    exit /b 1
)
if not defined PYW set "PYW=%PY%"

rem --- Проверка зависимостей (иначе pythonw молча упадёт) ---
"%PY%" -c "import pyMeow, dearpygui, PIL, win32api, keyboard, zstandard" >nul 2>&1
if errorlevel 1 (
    echo [ошибка] Зависимости не установлены. Запустите setup.bat, затем meow.bat.
    pause
    exit /b 1
)

rem --- 1. Свежий дамп оффсетов (нужен под текущую сборку CS2) ---
rem Дамп снимаем копией дампера из %TEMP%: из C:\opencode (защищённая папка
rem воркспейса) cs2-dumper.exe не видит процессы (oslayer: process not found).
rem Старый output\ заранее НЕ удаляем: если дамп не снялся, остаётся прежний
rem (раньше rmdir + неудачный дамп оставляли чита без output\ и ломали
rem ESP/ноускоп/снятие черноты скопа - схема читалась из GitHub, а он отстаёт).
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

rem --- 2. Запуск БЕЗ консоли ---
start "" "%PYW%" "%~dp0main.py"
endlocal
exit /b 0
