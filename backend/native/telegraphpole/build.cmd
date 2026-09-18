@echo off
setlocal
cd /d "%~dp0\..\..\.."
set "SDK=instrument-sdks\telegraphpole\windows"
set "SOURCE=backend\native\telegraphpole"
set "BUILD=.tools\telegraphpole-runner-build"
if not exist "%BUILD%" mkdir "%BUILD%"
if not defined VSINSTALLDIR (
    for /f "usebackq tokens=*" %%I in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do call "%%I\VC\Auxiliary\Build\vcvars64.bat"
)
where cl >nul 2>&1
if errorlevel 1 exit /b 1
lib /nologo /machine:x64 /def:"%SOURCE%\TelegraphPole.def" /out:"%BUILD%\TelegraphPole.lib"
if errorlevel 1 exit /b 1
cl /nologo /std:c++17 /EHsc /MD /O2 /utf-8 /I"%SDK%" "%SOURCE%\runner.cpp" /Fo"%BUILD%\runner.obj" /Fe"%SDK%\ndt-telegraphpole.exe" /link /Brepro "%BUILD%\TelegraphPole.lib"
exit /b %errorlevel%
