@echo off
setlocal
if "%~1"=="" (
    echo Usage: build.cmd SDK_DIRECTORY [OUTPUT_DIRECTORY] [--result-data]
    exit /b 2
)
set "SDK=%~f1"
set "SOURCE=%~dp0"
set "BUILD=%~f2"
set "RESULT_DATA="
if not "%~3"=="" (
    if not "%~3"=="--result-data" exit /b 2
    set "RESULT_DATA=/DIAE_RESULT_DATA"
)
if not defined BUILD for %%I in ("%~dp0..\..\..\.tools\iae-runner-build\windows") do set "BUILD=%%~fI"
if not exist "%SDK%\AnaData.h" exit /b 2
if not exist "%SDK%\IAEAnaExport.h" exit /b 2
if not exist "%SDK%\IAE_Ana.dll" exit /b 2
if /i not "%VSCMD_ARG_TGT_ARCH%"=="x64" (
    for /f "usebackq tokens=*" %%I in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do call "%%I\VC\Auxiliary\Build\vcvars64.bat"
)
where cl >nul 2>&1
if errorlevel 1 exit /b 1
if not exist "%BUILD%" mkdir "%BUILD%"
lib /nologo /machine:x64 /def:"%SOURCE%IAE_Ana.def" /out:"%BUILD%\IAE_Ana.lib"
if errorlevel 1 exit /b 1
cl /nologo /std:c++17 /EHsc /MD /O2 /utf-8 /W4 %RESULT_DATA% /I"%SDK%" "%SOURCE%runner.cpp" /Fo"%BUILD%\runner.obj" /Fe"%BUILD%\ndt-iae.exe" /link /Brepro "%BUILD%\IAE_Ana.lib"
exit /b %errorlevel%
