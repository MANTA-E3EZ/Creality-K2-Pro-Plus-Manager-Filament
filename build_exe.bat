@echo off
setlocal
cd /d "%~dp0"

rem Fail early with a useful message instead of a confusing PyInstaller import error.
for %%F in (CrealityFilamentManager.py CrealityFilamentManager_K2Pro.py filament_gui.py filament_shared.py filament_core.py filament_tracker.py update_filament_calibration.py) do (
    if not exist "%%F" (
        echo FEHLER: Erforderliche Projektdatei fehlt: %%F
        goto :missing_file
    )
)

py -3 -m venv .venv
if errorlevel 1 goto :error
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
if errorlevel 1 goto :error
python -m pip install pyinstaller paramiko
if errorlevel 1 goto :error

rem filament_tracker.py is bundled for the GUI's runtime SFTP upload.
if exist "filament_tracker.py" (
    python -m PyInstaller --noconfirm --clean --onefile --windowed --name CrealityFilamentManager --paths "." --hidden-import filament_core --hidden-import filament_shared --hidden-import filament_gui --hidden-import filament_tracker --hidden-import update_filament_calibration --hidden-import CrealityFilamentManager_K2Pro --hidden-import paramiko --collect-submodules paramiko --hidden-import tkinter --hidden-import tkinter.ttk --hidden-import tkinter.filedialog --hidden-import tkinter.messagebox --hidden-import tkinter.simpledialog --hidden-import tkinter.colorchooser --add-data "filament_tracker.py;." CrealityFilamentManager.py
) else (
    echo FEHLER: Erforderliche Laufzeitdatei fehlt: filament_tracker.py
    goto :missing_file
)
if errorlevel 1 goto :error

echo Erfolgreich erstellt: dist\CrealityFilamentManager.exe
echo Paramiko wird fuer SSH/SFTP und Tracker-Installation benoetigt.
pause
exit /b 0

:missing_file
echo Build abgebrochen: Bitte alle genannten Projektdateien in denselben Ordner wie build_exe.bat legen.
pause
exit /b 2

:error
echo Build fehlgeschlagen. Fehlercode: %errorlevel%
pause
exit /b %errorlevel%
