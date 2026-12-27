@echo off
chcp 65001 >nul 2>&1
setlocal
cd /d "%~dp0"

rem ============================================================================
rem  Установка neron_cat: .venv + зависимости + cs2-dumper.exe.
rem  Запускать один раз после клонирования; затем meow.bat и start_nw.bat/start_fw.bat.
rem ============================================================================

rem --- 1. Python 3.10+ ---
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
    where python >nul 2>&1 && set "PY=python"
)
if not defined PY (
    echo [ошибка] Python 3 не найден в PATH. Установите Python 3.11 или 3.12 и повторите.
    pause
    exit /b 1
)
%PY% -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 (
    echo [ошибка] Нужен Python 3.10 или новее.
    pause
    exit /b 1
)

rem --- 2. Виртуальное окружение .venv ---
if not exist ".venv\Scripts\python.exe" (
    echo Создаю .venv ...
    %PY% -m venv .venv
    if errorlevel 1 (
        echo [ошибка] Не удалось создать .venv.
        pause
        exit /b 1
    )
)
set "VPY=%~dp0.venv\Scripts\python.exe"

rem --- 3. Зависимости ---
echo Устанавливаю зависимости из requirements.txt ...
"%VPY%" -m pip install --upgrade pip
if errorlevel 1 goto :fail
"%VPY%" -m pip install -r requirements.txt
if errorlevel 1 goto :fail

rem --- 4. cs2-dumper.exe: свежий дамп оффсетов под текущую сборку CS2 ---
set "DUMPER_URL=https://github.com/a2x/cs2-dumper/releases/latest/download/cs2-dumper.exe"
if exist "cs2-dumper.new" del /q "cs2-dumper.new" >nul 2>&1
echo Скачиваю cs2-dumper.exe ...
where curl.exe >nul 2>&1
if not errorlevel 1 (
    curl.exe -L --fail --silent --show-error -o "cs2-dumper.new" "%DUMPER_URL%"
    if errorlevel 1 if exist "cs2-dumper.new" del /q "cs2-dumper.new" >nul 2>&1
) else (
    certutil -urlcache -split -f "%DUMPER_URL%" "cs2-dumper.new" >nul 2>&1
)
if exist "cs2-dumper.new" (
    move /y "cs2-dumper.new" "cs2-dumper.exe" >nul
    echo cs2-dumper.exe обновлён.
) else (
    if exist "cs2-dumper.exe" (
        echo [предупреждение] Не удалось скачать новый cs2-dumper.exe - оставляю существующий.
    ) else (
        echo [предупреждение] cs2-dumper.exe не скачан и отсутствует - output будет пустым.
    )
)

echo.
echo Готово. Теперь запустите meow.bat, затем start_nw.bat или start_fw.bat.
pause
endlocal
exit /b 0

:fail
echo [ошибка] Установка зависимостей не удалась. Проверьте интернет/прокси и повторите setup.bat.
pause
endlocal
exit /b 1
