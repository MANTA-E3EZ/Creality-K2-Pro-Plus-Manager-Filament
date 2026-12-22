# Creality Filament Manager (K2 Plus / K2 Pro)

Kombinierte Tkinter-Anwendung mit einer Startauswahl für K2 Plus und K2 Pro. Die Nutzdaten- und GUI-Module stammen aus den bereitgestellten Programmen; die K2-Plus-Bestands-/Verbrauchsfunktionen der neueren Upload-Revision sind enthalten.

## Start

```bash
python CrealityFilamentManager.py
```

Optional kann beim Start ein K2-Pro-Bundle angegeben werden:

```bash
python CrealityFilamentManager.py "Creality K2 Pro 0.4 nozzle.creality_printer"
```

K2 Plus: lokale Materialdatenbank oder Druckerverbindung per SSH/SFTP öffnen, filtern, bearbeiten, löschen, neu anlegen, Kalibrierung/Temperaturen sowie Filamentbestand und Verbrauch verwalten. Fernzugriff verwendet Paramiko und fragt das Passwort bei der Sitzung ab. Die ursprünglichen Plus-Editorfunktionen sind im separaten Fenster erhalten.

K2 Pro: Creality-`.creality_printer`/ZIP-Bundle laden, nach Hersteller und Typ filtern, Profile bearbeiten/anlegen, Spulen verwalten und eine neue Bundle-Datei exportieren. Das Ausgangsbundle wird nicht verändert. Materialvorschläge (PLA, PETG, ABS, ASA, TPU, PA, PC), Farbnamen/Hex-Farben und die Herstellerliste (u. a. Eryone) werden gemeinsam über `filament_shared.py` bereitgestellt.

## PyInstaller unter Windows

`build_exe.bat` in diesem Ordner ausführen. Das Skript legt eine virtuelle Umgebung an und baut `dist\CrealityFilamentManager.exe`. Tkinter muss in der Python-Installation verfügbar sein; Paramiko wird für K2-Plus-SSH installiert. Die Kalibrierungs-CLI `update_filament_calibration.py` und der Moonraker-Tracker `filament_tracker.py` bleiben als separate Hilfsprogramme verwendbar.

JSON-Bestandsdaten werden vor dem Schreiben validiert und atomar ersetzt; vorhandene lokale Zieldateien erhalten ein Zeitstempel-Backup. Datenbank-/Bundle-Exporte erfolgen aus der GUI mit vorhandener Sicherungs-/Originalschutzlogik.
