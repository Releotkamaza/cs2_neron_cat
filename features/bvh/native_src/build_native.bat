@echo off
rem Сборка нативного BVH-трассировщика (MSVC BuildTools 2022).
rem Запуск: build_native.bat  (из этой папки или любой — путь берётся от скрипта)
setlocal
set SRC=%~dp0bvh_native.c
set OUT=%~dp0..\_bvh_native.dll
set OBJ=%~dp0bvh_native.obj
set IMPLIB=%~dp0_bvh_native.lib
call "C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat" >nul 2>&1
cl /nologo /O2 /MT /fp:precise /W3 /c "%SRC%" /Fo"%OBJ%"
if errorlevel 1 exit /b 1
link /nologo /DLL /OUT:"%OUT%" /IMPLIB:"%IMPLIB%" "%OBJ%"
if errorlevel 1 exit /b 1
del "%OBJ%" >nul 2>&1
del "%IMPLIB%" >nul 2>&1
del "%~dp0_bvh_native.exp" >nul 2>&1
echo BUILD_OK %OUT%
endlocal
