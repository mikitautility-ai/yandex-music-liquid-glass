@echo off
setlocal
cd /d "%~dp0"
echo [1/2] Building YandexMusicWidget.exe v4 (PyInstaller --noconsole --onefile)...
".venv\Scripts\pyinstaller.exe" --noconsole --onefile --clean --name "YandexMusicWidget" --icon "icon.ico" --collect-submodules winrt --hidden-import pycaw.pycaw --hidden-import comtypes.stream --exclude-module PyQt6.QtNetwork --exclude-module PyQt6.QtQml --exclude-module PyQt6.QtQuick --exclude-module PyQt6.QtSql --exclude-module PyQt6.QtTest --exclude-module PyQt6.QtXml --exclude-module PyQt6.QtPdf --exclude-module PyQt6.QtDBus widget.py
if errorlevel 1 (
    echo [ERROR] Build failed.
    exit /b 1
)
echo [2/2] Done! Output: "%~dp0dist\YandexMusicWidget.exe"
endlocal
