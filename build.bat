@echo off
REM Build a single-file exe.
REM All text in this file is ASCII on purpose: .bat is read as ANSI/GBK,
REM Chinese characters inside would break the PyInstaller --name argument.
cd /d "%~dp0"
py build_exe.py
pause
