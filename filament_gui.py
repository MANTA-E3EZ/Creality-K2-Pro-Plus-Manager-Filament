#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Creality K2 Plus Filamentdatenbank-Editor (Windows/Linux, Tkinter + Paramiko)."""
import json
import os
import re
import shlex
import tempfile
import socket
import math
import urllib.request
from datetime import datetime
from pathlib import PurePosixPath

from filament_shared import MATERIALS, VENDORS
from filament_core import COLOR_CHOICES, COLOR_NAMES, TEMPERATURE_FIELDS, create_material, material_type, normalize_color, temperature_values, validate_database, validate_temperatures, NOZZLE_DIAMETERS, nozzle_diameters, rename_material, rename_all, duplicate_material, validate_stock, stock_json_bytes, mm_to_gram, meter_to_gram, record_consumption, undo_last_consumption

DEFAULT_HOST = "192.168.178.71"
DEFAULT_USER = "root"
DEFAULT_REMOTE_PATH = "/mnt/UDISK/creality/userdata/box/material_database.json"


def _maybe_reboot_after_save(save_succeeded, reboot_enabled, reboot_callable):
    """Startet den Drucker nur nach bestätigtem Speichern und aktivierter Option."""
    if save_succeeded and reboot_enabled:
        return reboot_callable()
    return False


def _query_print_state(host, timeout=2):
    """Liest Moonraker-Print-Stats kurzzeitig; Rückgabe: True, False oder None."""
    url = "http://{}:7125/printer/objects/query?print_stats".format(host.strip())
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
        state = result.get("result", {}).get("status", {}).get("print_stats", {}).get("state")
        if state is None:
            return None
        return str(state).lower() in ("printing", "paused")
    except Exception:
        return None


def _restart_disconnect_is_expected(exc):
    """Erkennt SSH-Abbrüche, die der Drucker beim Start von reboot auslöst."""
    expected_types = (EOFError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
    if isinstance(exc, expected_types):
        return True
    detail = str(exc).lower()
    disconnect_markers = (
        "eof", "closed", "reset", "broken pipe", "transport is not active",
        "session not active", "session is down", "connection lost", "connection aborted",
    )
    if any(token in detail for token in disconnect_markers):
        return True
    try:
        import paramiko
        return isinstance(exc, paramiko.SSHException) and any(
            token in detail for token in disconnect_markers)
    except ImportError:
        return False


def _issue_reboot(client, timeout=3):
    """Sendet ``reboot`` direkt per bestehender SSH-Verbindung als root.

    Der Drucker kann die SSH-Verbindung sofort nach Annahme des Befehls
    schließen. Ein solcher EOF/Transportabbruch gilt als erfolgreiche Übergabe;
    auf eine Exit-Status-Antwort wird deshalb nicht gewartet.
    """
    try:
        client.exec_command("reboot", timeout=timeout)
    except Exception as exc:
        if _restart_disconnect_is_expected(exc):
            return "SSH reboot (Verbindung nach Übergabe geschlossen)"
        raise
    return "SSH reboot"


def _number(value, label, low, high):
    try:
        number = float(str(value).strip().replace(",", "."))
    except (ValueError, TypeError):
        raise ValueError("{} muss eine Zahl sein.".format(label))
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError("{} muss eine endliche Zahl zwischen {} und {} sein.".format(label, low, high))
    return number


def apply_edit(entry, pa=None, flow=None, colors=None, temperatures=None, nozzle=None):
    """Validiert und wendet GUI-Bearbeitungen ohne GUI oder Drucker an."""
    kv = entry.get("kvParam")
    if not isinstance(kv, dict) or not isinstance(entry.get("base"), dict):
        raise ValueError("Filamenteintrag ist unvollständig.")
    if nozzle is not None:
        nozzle = str(nozzle).strip()
        if nozzle not in NOZZLE_DIAMETERS:
            raise ValueError("Düsendurchmesser muss 0.2, 0.4 oder 0.6 sein.")
        entry["nozzleDiameter"] = [nozzle]
    if pa not in (None, ""):
        kv["pressure_advance"] = format(_number(pa, "PA", 0, 1), ".12g")
        kv["enable_pressure_advance"] = "1"
    if flow not in (None, ""):
        kv["filament_flow_ratio"] = format(_number(flow, "Flow", .5, 1.5), ".12g")
    if colors is not None:
        normalized = [normalize_color(part) for part in (colors if isinstance(colors, (list, tuple)) else str(colors).split(",")) if str(part).strip()]
        if not normalized:
            raise ValueError("Bitte mindestens eine Farbe angeben.")
        entry["base"]["colors"] = normalized
        kv["default_filament_colour"] = normalized[0]
    if temperatures and any(value not in (None, "") for value in temperatures.values()):
        current = temperature_values(entry)
        parsed, _ = validate_temperatures(temperatures, current)
        for key, value in parsed.items():
            kv[key] = value
        if "nozzle_temperature_range_low" in parsed:
            entry["base"]["minTemp"] = int(parsed["nozzle_temperature_range_low"])
        if "nozzle_temperature_range_high" in parsed:
            entry["base"]["maxTemp"] = int(parsed["nozzle_temperature_range_high"])
    return entry


def filament_row_values(entry):
    """Build the GUI table values from one material entry (also used by tests)."""
    base, kv = entry["base"], entry["kvParam"]
    colors = base.get("colors", [])
    if isinstance(colors, str):
        colors = [colors]
    colors = [str(color) for color in colors] if isinstance(colors, list) else []
    temps = temperature_values(entry)
    temp_display = "/".join(str(temps.get(key, "–")) if temps.get(key) not in (None, "") else "–" for key in TEMPERATURE_FIELDS)
    return (base.get("brand", ""), base.get("name", ""), material_type(entry), ", ".join(colors),
            kv.get("pressure_advance", ""), kv.get("filament_flow_ratio", ""), temp_display,
            ", ".join(nozzle_diameters(entry)), "", "")


def sort_filament_rows(rows, column, descending=False):
    """Sortiert (iid, Werte)-Zeilen GUI-unabhängig und hält Leerwerte am Ende."""
    numeric_columns = {"pa", "flow", "temps", "nozzle", "remaining", "stock_pct"}

    def numeric_value(value):
        text = str(value).strip()
        if column == "temps":
            parts = text.split("/")
            # Min-Temperatur bevorzugen, bei fehlender/ungültiger Min-Temp.
            # die Normal-Print-Temperatur (drittes Feld) heranziehen.
            candidates = (parts[0], parts[2] if len(parts) > 2 else "")
        elif column == "nozzle":
            candidates = text.split(",")
        else:
            candidates = (text,)
        for candidate in candidates:
            candidate = candidate.strip()
            if candidate in ("", "–", "-"):
                continue
            try:
                number = float(candidate.replace("%", "").replace(",", "."))
                return number if math.isfinite(number) else None
            except (ValueError, TypeError):
                continue
        return None

    def key_for(row):
        iid, values = row
        value = values[{"brand": 0, "name": 1, "type": 2, "color": 3,
                        "pa": 4, "flow": 5, "temps": 6, "nozzle": 7, "remaining": 8, "stock_pct": 9}[column]]
        if column in numeric_columns:
            number = numeric_value(value)
            return (number is None, number if number is not None else 0, iid)
        if column == "color":
            colors = []
            for color in str(value).split(","):
                color = color.strip()
                try:
                    color = normalize_color(color)
                except ValueError:
                    pass
                colors.append(str(color).casefold())
            return (False, ", ".join(colors), iid)
        return (False, str(value).casefold(), iid)

    # Ungültige numerische Werte bleiben unten, auch bei absteigender Sortierung.
    if column in numeric_columns:
        valid = [row for row in rows if numeric_value(row[1][{"pa": 4, "flow": 5, "temps": 6, "nozzle": 7, "remaining": 8, "stock_pct": 9}[column]]) is not None]
        invalid = [row for row in rows if numeric_value(row[1][{"pa": 4, "flow": 5, "temps": 6, "nozzle": 7, "remaining": 8, "stock_pct": 9}[column]]) is None]
        return sorted(valid, key=key_for, reverse=descending) + invalid
    return sorted(rows, key=key_for, reverse=descending)


def delete_material(data, index):
    """Entfernt exakt den Eintrag am ursprünglichen Listenindex und hält count konsistent."""
    entries = validate_database(data)
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(entries):
        raise IndexError("Der ausgewählte Filamenteintrag ist nicht mehr vorhanden.")
    removed = entries.pop(index)
    if "count" in data["result"]:
        data["result"]["count"] = len(entries)
    validate_database(data)
    return removed


def serialize_database(data, original=None):
    validate_database(data)
    indent, newline = 2, "\n"
    if original:
        match = re.search(r"\n( +)\S", original)
        indent = len(match.group(1)) if match else 2
        newline = "\r\n" if "\r\n" in original else "\n"
    text = json.dumps(data, ensure_ascii=False, indent=indent) + newline
    validate_database(json.loads(text))
    return text.encode("utf-8")


class FilamentApp:
    def __init__(self, root):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk, self.root = tk, ttk, root
        self.root.title("Creality K2 Plus – Filamentdatenbank")
        self.root.geometry("1260x840")
        self.root.minsize(1050, 700)
        self.data = None
        self.raw = None
        self.entries = []
        self.selected_index = None
        self.sort_column = None
        self.sort_descending = False
        self._build()

    def _build(self):
        tk, ttk = self.tk, self.ttk
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(2, weight=1)
        conn = ttk.LabelFrame(self.root, text="Druckerverbindung (SSH/SFTP)", padding=8)
        conn.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 5))
        for c, weight in ((1, 1), (3, 1)):
            conn.columnconfigure(c, weight=weight)
        self.host = tk.StringVar(value=DEFAULT_HOST)
        self.user = tk.StringVar(value=DEFAULT_USER)
        self.password = tk.StringVar(value="")
        self.port = tk.StringVar(value="22")
        self.remote_path = tk.StringVar(value=DEFAULT_REMOTE_PATH)
        for label, var, row, col, width in (("Host", self.host, 0, 0, 18), ("Benutzer", self.user, 0, 2, 12), ("Passwort", self.password, 0, 4, 16)):
            ttk.Label(conn, text=label).grid(row=row, column=col, sticky="w", padx=(0, 5))
            ent = ttk.Entry(conn, textvariable=var, width=width, show="*" if label == "Passwort" else "")
            ent.grid(row=row, column=col + 1, sticky="ew", padx=(0, 12))
        ttk.Label(conn, text="Datenbankpfad").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(conn, textvariable=self.remote_path).grid(row=1, column=1, columnspan=3, sticky="ew", padx=(0, 10), pady=(8, 0))
        ttk.Label(conn, text="Port").grid(row=1, column=4, sticky="w", pady=(8, 0))
        ttk.Entry(conn, textvariable=self.port, width=6).grid(row=1, column=5, sticky="w", pady=(8, 0))
        ttk.Button(conn, text="DB per SFTP laden", command=self.load_remote).grid(row=0, column=6, padx=3)
        ttk.Button(conn, text="Lokale JSON öffnen…", command=self.open_local).grid(row=1, column=6, padx=3, pady=(8, 0))

        bar = ttk.Frame(self.root, padding=(10, 4))
        bar.grid(row=1, column=0, sticky="ew")
        ttk.Label(bar, text="Suche").pack(side="left")
        self.search = tk.StringVar()
        self.search.trace_add("write", lambda *_: self.refresh_list())
        ttk.Entry(bar, textvariable=self.search, width=36).pack(side="left", padx=6)
        ttk.Label(bar, text="Typ").pack(side="left", padx=(12, 2))
        self.type_filter = tk.StringVar(value="Alle")
        self.type_combo = ttk.Combobox(bar, textvariable=self.type_filter, state="readonly", width=16, values=["Alle"])
        self.type_combo.pack(side="left")
        self.type_combo.bind("<<ComboboxSelected>>", lambda _e: self.refresh_list())
        ttk.Label(bar, text="Düse").pack(side="left", padx=(8, 2))
        self.nozzle_filter = tk.StringVar(value="Alle")
        self.nozzle_filter_combo = ttk.Combobox(bar, textvariable=self.nozzle_filter, state="readonly", width=7, values=["Alle"] + list(NOZZLE_DIAMETERS))
        self.nozzle_filter_combo.pack(side="left")
        self.nozzle_filter_combo.bind("<<ComboboxSelected>>", lambda _e: self.refresh_list())
        ttk.Button(bar, text="Filament löschen", command=self.delete_selected).pack(side="right", padx=3)
        ttk.Button(bar, text="Verbrauch eintragen", command=self.stock_consumption_dialog).pack(side="right", padx=3)
        ttk.Button(bar, text="Kopieren", command=self.duplicate_selected).pack(side="right", padx=3)
        ttk.Button(bar, text="Neu anlegen", command=self.new_material).pack(side="right", padx=3)
        ttk.Button(bar, text="Änderungen auf Drucker speichern", command=self.save_remote).pack(side="right", padx=3)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.grid(row=2, column=0, sticky="nsew", padx=10, pady=4)
        self.filament_tab = ttk.Frame(self.notebook)
        self.stock_tab = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(self.filament_tab, text="Filamente")
        self.notebook.add(self.stock_tab, text="Bestand")
        body = ttk.Panedwindow(self.filament_tab, orient="horizontal")
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        right = ttk.LabelFrame(body, text="Ausgewähltes Filament bearbeiten", padding=12)
        body.add(left, weight=3)
        body.add(right, weight=2)
        cols = ("brand", "name", "type", "color", "pa", "flow", "temps", "nozzle", "remaining", "stock_pct")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        self.column_labels = {"brand": "Marke", "name": "Name", "type": "Typ", "color": "Farbe",
                              "pa": "PA", "flow": "Flow", "temps": "Min/1L/Norm/Max °C", "nozzle": "Düse", "remaining": "Rest g", "stock_pct": "Bestand %"}
        for key, label, width in (("brand", "Marke", 110), ("name", "Name", 180), ("type", "Typ", 75), ("color", "Farbe", 100), ("pa", "PA", 58), ("flow", "Flow", 58), ("temps", "Min/1L/Norm/Max °C", 130), ("nozzle", "Düse", 58), ("remaining", "Rest g", 70), ("stock_pct", "Bestand %", 78)):
            self.tree.heading(key, text=label, command=lambda col=key: self.sort_by_column(col))
            self.tree.column(key, width=width, minwidth=55, anchor="w")
        ys = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        xs = ttk.Scrollbar(left, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        left.rowconfigure(0, weight=1); left.columnconfigure(0, weight=1)
        self.tree.bind("<<TreeviewSelect>>", self.select_entry)
        self.tree.bind("<Button-3>", self._filament_context_menu)
        self.edit_brand = tk.StringVar(); self.edit_name = tk.StringVar(); self.edit_type = tk.StringVar()
        self.edit_pa = tk.StringVar(); self.edit_flow = tk.StringVar(); self.edit_color = tk.StringVar()
        self.edit_nozzle = tk.StringVar(value="0.4")
        ttk.Label(right, text="Marke").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(right, textvariable=self.edit_brand).grid(row=0, column=1, sticky="ew")
        ttk.Label(right, text="Name").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(right, textvariable=self.edit_name).grid(row=1, column=1, sticky="ew")
        ttk.Label(right, text="Typ").grid(row=2, column=0, sticky="w", pady=4)
        self.edit_type_combo = ttk.Combobox(right, textvariable=self.edit_type, width=18)
        self.edit_type_combo.grid(row=2, column=1, sticky="ew")
        ttk.Label(right, text="Düse (mm)").grid(row=3, column=0, sticky="w", pady=6)
        ttk.Combobox(right, textvariable=self.edit_nozzle, state="readonly", values=NOZZLE_DIAMETERS, width=16).grid(row=3, column=1, sticky="ew")
        ttk.Label(right, text="PA (0–1.0)").grid(row=4, column=0, sticky="w", pady=6)
        ttk.Entry(right, textvariable=self.edit_pa, width=18).grid(row=4, column=1, sticky="ew")
        ttk.Label(right, text="Flow (0.5–1.5)").grid(row=5, column=0, sticky="w", pady=6)
        ttk.Entry(right, textvariable=self.edit_flow, width=18).grid(row=5, column=1, sticky="ew")
        ttk.Label(right, text="Farbname").grid(row=6, column=0, sticky="w", pady=6)
        self.color_combo = ttk.Combobox(right, textvariable=self.edit_color, values=COLOR_CHOICES, width=18)
        self.color_combo.grid(row=6, column=1, sticky="ew")
        self.color_combo.bind("<<ComboboxSelected>>", self.color_name_selected)
        ttk.Label(right, text="Hex (#RRGGBB/A)").grid(row=7, column=0, sticky="w", pady=6)
        self.hex_color = tk.StringVar()
        ttk.Entry(right, textvariable=self.hex_color).grid(row=7, column=1, sticky="ew")
        self.swatch = tk.Label(right, text="   ", relief="solid", bd=1, width=6)
        self.swatch.grid(row=7, column=2, padx=6)
        self.hex_color.trace_add("write", lambda *_: self.update_swatch())
        ttk.Button(right, text="Farbe wählen…", command=self.pick_color).grid(row=8, column=1, sticky="w", pady=6)
        self.edit_temperatures = {key: tk.StringVar() for key in TEMPERATURE_FIELDS}
        temp_labels = {
            "nozzle_temperature_range_low": "Anfangs-/Min-Temp. (°C)",
            "nozzle_temperature_initial_layer": "First Layer (°C)",
            "nozzle_temperature": "Normal Print (°C)",
            "nozzle_temperature_range_high": "Maximal-Temp. (°C)",
        }
        for row, key in enumerate(TEMPERATURE_FIELDS, 9):
            ttk.Label(right, text=temp_labels[key]).grid(row=row, column=0, sticky="w", pady=4)
            ttk.Entry(right, textvariable=self.edit_temperatures[key], width=18).grid(row=row, column=1, sticky="ew")
        ttk.Button(right, text="Auf Listeintrag anwenden", command=self.apply_selected).grid(row=13, column=0, columnspan=3, sticky="ew", pady=(10, 4))
        ttk.Button(right, text="Marke umbenennen (alle)", command=lambda: self.rename_all_dialog("brand")).grid(row=14, column=0, columnspan=3, sticky="ew", pady=2)
        ttk.Button(right, text="Typ umbenennen (alle)", command=lambda: self.rename_all_dialog("kind")).grid(row=15, column=0, columnspan=3, sticky="ew", pady=2)
        ttk.Label(right, text="Die lokale Arbeitskopie wird erst mit\n„Änderungen auf Drucker speichern“ übertragen.", justify="left").grid(row=16, column=0, columnspan=3, sticky="w", pady=6)
        right.columnconfigure(1, weight=1)
        self.status = tk.StringVar(value="Bereit. Passwort wird nur im Eingabefeld gehalten.")
        ttk.Label(self.root, textvariable=self.status, relief="sunken", anchor="w", padding=5).grid(row=3, column=0, sticky="ew", padx=10, pady=(3, 8))
        self._build_stock_tab()

    def _build_stock_tab(self):
        tk, ttk = self.tk, self.ttk
        self.stock_data = {"active": None, "spools": {}}
        self._stock_loaded = False
        self.stock_name = tk.StringVar(); self.stock_total = tk.StringVar(value="1000")
        self.stock_remaining = tk.StringVar(value="1000"); self.stock_density = tk.StringVar(value="1.24")
        self.stock_warn = tk.StringVar(value="100"); self.stock_local = tk.BooleanVar(value=False)
        self.stock_local_path = tk.StringVar(value=os.path.abspath("filament_stock.json"))
        tab = self.stock_tab
        ttk.Label(tab, text="Filament (aus geladener material_database.json)").grid(row=0, column=0, sticky="w", pady=5)
        self.stock_combo = ttk.Combobox(tab, textvariable=self.stock_name, state="readonly", width=55)
        self.stock_combo.grid(row=0, column=1, columnspan=3, sticky="ew", padx=6)
        self.stock_combo.bind("<<ComboboxSelected>>", self._stock_selected)
        for row, label, var in ((1,"Spulengewicht (g)",self.stock_total),(2,"Restmenge (g)",self.stock_remaining),(3,"Dichte (g/cm³)",self.stock_density),(4,"Warnschwelle (g)",self.stock_warn)):
            ttk.Label(tab,text=label).grid(row=row,column=0,sticky="w",pady=5)
            ttk.Entry(tab,textvariable=var,width=18).grid(row=row,column=1,sticky="w",padx=6)
        self.stock_warning = ttk.Label(tab, text="", foreground="red")
        self.stock_warning.grid(row=5,column=0,columnspan=3,sticky="w",pady=4)
        self.stock_progress = ttk.Progressbar(tab, mode="determinate", maximum=100)
        self.stock_progress.grid(row=6,column=0,columnspan=3,sticky="ew",pady=4)
        self.stock_percent = ttk.Label(tab,text="0%")
        self.stock_percent.grid(row=6,column=3,sticky="w",padx=6)
        buttons = ttk.Frame(tab); buttons.grid(row=7,column=0,columnspan=4,sticky="w",pady=8)
        for label, command in (("Speichern/Ändern",self.stock_save), ("Verbrauch eintragen",self.stock_consumption_dialog), ("Letzten Verbrauch rückgängig",self.stock_undo), ("Als aktiv setzen",self.stock_set_active), ("Löschen",self.stock_delete), ("Neu laden",self.stock_reload), ("Restmenge manuell korrigieren",self.stock_correct), ("Neue Spule (Rest = Spulengewicht)",self.stock_new_spool)):
            ttk.Button(buttons,text=label,command=command).pack(side="left",padx=3,pady=2)
        ttk.Checkbutton(tab,text="Lokale Testdatei verwenden",variable=self.stock_local).grid(row=8,column=0,sticky="w",pady=5)
        ttk.Entry(tab,textvariable=self.stock_local_path,width=55).grid(row=8,column=1,columnspan=2,sticky="ew",padx=5)
        self.stock_mirror = tk.BooleanVar(value=False)
        ttk.Checkbutton(tab,text="Restmenge in Notizfeld (filament_notes) der DB spiegeln (Best-Effort, manuell)",variable=self.stock_mirror,command=self._stock_mirror).grid(row=9,column=0,columnspan=4,sticky="w",pady=5)
        ttk.Button(tab,text="Tracker auf Drucker installieren",command=self.install_tracker).grid(row=10,column=0,sticky="w",pady=8)
        ttk.Label(tab,text="Verbrauchsverlauf").grid(row=11,column=0,sticky="w",pady=(8,2))
        self.stock_log_tree=ttk.Treeview(tab,columns=("date","spool","grams","note"),show="headings",height=6)
        for key,label,width in (("date","Datum",155),("spool","Filament",220),("grams","Verbrauch g",90),("note","Druck / Notiz",300)):
            self.stock_log_tree.heading(key,text=label);self.stock_log_tree.column(key,width=width,anchor="w")
        self.stock_log_tree.grid(row=12,column=0,columnspan=4,sticky="nsew")
        tab.rowconfigure(12,weight=1)
        tab.columnconfigure(1,weight=1); tab.columnconfigure(2,weight=1)
        self._refresh_stock_materials()

    def _stock_material_name(self, entry):
        base=entry.get("base",{}); color=base.get("colors",[]); color=color[0] if color else ""
        return "{} {} {} [Farbe: {} | id: {}]".format(base.get("brand",""),base.get("name",""),material_type(entry),color,base.get("id","" )).strip()

    def _refresh_stock_materials(self):
        if not hasattr(self,"stock_combo"): return
        self.stock_materials = {}
        for entry in self.entries:
            if isinstance(entry,dict): self.stock_materials[self._stock_material_name(entry)] = entry
        self.stock_combo["values"] = sorted(self.stock_materials,key=str.casefold)
        self._stock_render()

    def _stock_selected(self,_event=None):
        name=self.stock_name.get()
        if not name:return
        item=self.stock_data.get("spools",{}).get(name)
        entry=self.stock_materials.get(name,{})
        density=(entry.get("base",{}).get("density") or entry.get("kvParam",{}).get("filament_density") or 1.24)
        self.stock_total.set(str(item.get("total_g",1000) if item else 1000))
        self.stock_remaining.set(str(item.get("remaining_g",1000) if item else 1000))
        self.stock_density.set(str(item.get("density",density) if item else density))
        self.stock_warn.set(str(item.get("warn_g",100) if item else 100)); self._stock_render()

    def _stock_render(self):
        if not hasattr(self,"stock_progress"): return
        item=self.stock_data.get("spools",{}).get(self.stock_name.get(),{})
        total=float(item.get("total_g",0) or 0); remaining=float(item.get("remaining_g",0) or 0); warn=float(item.get("warn_g",100) or 0)
        pct=max(0,min(100,remaining/total*100)) if total else 0
        self.stock_progress["value"]=pct; self.stock_percent.configure(text="{:.1f}% ({:.1f} g)".format(pct,remaining))
        self._stock_refresh_log()
        if hasattr(self,"tree") and not getattr(self,"_refreshing_list",False): self.refresh_list()
        self.stock_warning.configure(text="WARNUNG: Restmenge unter Warnschwelle!" if item and remaining<=warn else "")

    def _stock_read_remote(self,client):
        remote="/mnt/UDISK/filament_stock.json"
        try:
            sftp=client.open_sftp()
            try:
                with sftp.open(remote,"rb") as stream: raw=stream.read()
            finally:sftp.close()
        except Exception: raw=self._fallback_load(client,remote)
        return validate_stock(json.loads(raw.decode("utf-8-sig")))

    def _stock_write_remote(self,client,data):
        remote="/mnt/UDISK/filament_stock.json"; payload=stock_json_bytes(data); stamp=datetime.now().strftime("%Y%m%d-%H%M%S")
        try:sftp=client.open_sftp()
        except Exception:
            # Stock-specific SSH fallback (the DB fallback validator expects result.list).
            temp=remote+".tmp"; stamp=datetime.now().strftime("%Y%m%d-%H%M%S"); backup=remote+".bak."+stamp
            self._exec(client,"cat > {}".format(shlex.quote(temp)),payload)
            validate_stock(json.loads(self._exec(client,"cat {}".format(shlex.quote(temp))).decode("utf-8-sig")))
            exists=client.exec_command("test -e {}".format(shlex.quote(remote)),timeout=10)[1].channel.recv_exit_status()==0
            if exists:
                self._exec(client,"cp {} {}".format(shlex.quote(remote),shlex.quote(backup)))
            self._exec(client,"mv {} {}".format(shlex.quote(temp),shlex.quote(remote)))
            validate_stock(json.loads(self._exec(client,"cat {}".format(shlex.quote(remote))).decode("utf-8-sig")))
            return backup if exists else "kein vorheriger Bestand (neue Datei)"
        try:
            backup=remote+".bak."+stamp; temp=remote+".tmp."+stamp
            try:sftp.stat(remote)
            except OSError: pass
            else:
                try:sftp.stat(backup)
                except OSError: pass
                else: backup += ".1"
                sftp.get(remote,"/tmp/filament_stock.orig"); sftp.put("/tmp/filament_stock.orig",backup)
                try:os.unlink("/tmp/filament_stock.orig")
                except OSError:pass
            local=tempfile.NamedTemporaryFile(delete=False); local.write(payload); local.close()
            try:
                sftp.put(local.name,temp)
                try:sftp.posix_rename(temp,remote)
                except Exception as exc:
                    try:sftp.remove(temp)
                    except OSError:pass
                    raise RuntimeError("Atomarer SFTP-posix_rename nicht verfügbar; Bestand nicht ersetzt.") from exc
                with sftp.open(remote,"rb") as check: validate_stock(json.loads(check.read().decode("utf-8-sig")))
            finally:os.unlink(local.name)
        finally:sftp.close()
        return backup

    def _stock_persist(self):
        self.stock_data=validate_stock(self.stock_data)
        if self.stock_local.get():
            path=self.stock_local_path.get().strip()
            if not path: raise ValueError("Bitte lokalen Bestandsdateipfad angeben.")
            path=os.path.abspath(path); parent=os.path.dirname(path); os.makedirs(parent,exist_ok=True)
            payload=stock_json_bytes(self.stock_data)
            checked=validate_stock(json.loads(payload.decode("utf-8")))
            payload=stock_json_bytes(checked)
            if os.path.exists(path):
                stamp=datetime.now().strftime("%Y%m%d-%H%M%S"); backup=path+"."+stamp+".bak"; suffix=1
                while os.path.exists(backup): backup=path+"."+stamp+"."+str(suffix)+".bak"; suffix+=1
                import shutil; shutil.copy2(path,backup)
            fd,tmp=tempfile.mkstemp(dir=parent,prefix=".filament_stock_")
            try:
                with os.fdopen(fd,"wb") as stream:stream.write(payload);stream.flush();os.fsync(stream.fileno())
                with open(tmp,"rb") as check: validate_stock(json.load(check))
                os.replace(tmp,path)
            finally:
                if os.path.exists(tmp): os.unlink(tmp)
            self.status.set("Lokaler Bestand gespeichert: "+path)
        else:
            client=self._ssh()
            try: backup=self._stock_write_remote(client,self.stock_data)
            finally:client.close()
            self.status.set("Bestand auf Drucker gespeichert; Backup: {}".format(backup))
        self._stock_loaded = True
        self._stock_render()

    def stock_save(self):
        name=self.stock_name.get()
        if not name:return self._message("Filament fehlt","Bitte zuerst die Filamentdatenbank laden und ein Filament auswählen.",True)
        try:
            total=_number(self.stock_total.get(),"Spulengewicht",0.01,100000); remaining=_number(self.stock_remaining.get(),"Restmenge",0,100000)
            if remaining>total:raise ValueError("Restmenge darf nicht größer als Spulengewicht sein.")
            density=_number(self.stock_density.get(),"Dichte",0.01,10); warn=_number(self.stock_warn.get(),"Warnschwelle",0,100000)
            self.stock_data.setdefault("spools",{})[name]={"total_g":total,"remaining_g":remaining,"density":density,"warn_g":warn}
            if self.stock_mirror.get() and name in self.stock_materials:
                self.stock_materials[name].setdefault("kvParam",{})["filament_notes"]="Restmenge: {:.1f} g".format(remaining)
            self._stock_persist()
        except Exception as exc:self._message("Bestand speichern fehlgeschlagen",str(exc),True)

    def stock_set_active(self):
        if self.stock_name.get() not in self.stock_data.get("spools",{}):return self._message("Spule fehlt","Bitte Spulendaten zuerst speichern.",True)
        try:self.stock_data["active"]=self.stock_name.get(); self._stock_persist()
        except Exception as exc:self._message("Aktivieren fehlgeschlagen",str(exc),True)

    def stock_delete(self):
        name=self.stock_name.get()
        if name not in self.stock_data.get("spools",{}):return
        self.stock_data["spools"].pop(name)
        if self.stock_data.get("active")==name:self.stock_data["active"]=None
        try:self._stock_persist()
        except Exception as exc:self._message("Löschen fehlgeschlagen",str(exc),True)

    def stock_reload(self):
        try:
            if self.stock_local.get():self.stock_data=validate_stock(json.load(open(self.stock_local_path.get(),encoding="utf-8")))
            else:
                client=self._ssh()
                try:self.stock_data=self._stock_read_remote(client)
                finally:client.close()
            self._stock_loaded = True
            self._stock_selected(); self._stock_render(); self.status.set("Bestand neu geladen.")
        except FileNotFoundError:self.stock_data={"active":None,"spools":{}}; self._stock_loaded = True; self._stock_render(); self.status.set("Noch keine Bestandsdatei; wird beim nächsten Speichern angelegt.")
        except Exception as exc:self._message("Bestand laden fehlgeschlagen",str(exc),True)

    def _stock_refresh_log(self):
        if not hasattr(self, "stock_log_tree"): return
        self.stock_log_tree.delete(*self.stock_log_tree.get_children())
        records = self.stock_data.get("consumption_log", [])
        for index, record in reversed(list(enumerate(records))):
            self.stock_log_tree.insert("", "end", iid=str(index), values=(record.get("date", ""), record.get("spool", ""),
                "{:.2f}".format(float(record.get("grams", 0))), record.get("note", "")))

    def _ensure_stock_for_consumption(self):
        """Lädt den lokalen Standardbestand oder erzeugt ihn vor dem ersten Verbrauch."""
        if self._stock_loaded:
            return
        path = self.stock_local_path.get().strip() or os.path.abspath("filament_stock.json")
        self.stock_local_path.set(os.path.abspath(path))
        try:
            self.stock_data = validate_stock(json.load(open(path, encoding="utf-8-sig")))
            self.status.set("Lokaler Bestand geladen: " + os.path.abspath(path))
        except FileNotFoundError:
            self.stock_data = validate_stock({"active": None, "spools": {}})
            self.status.set("Leerer lokaler Bestand wird bei der ersten Buchung angelegt: " + os.path.abspath(path))
        self.stock_local.set(True)
        self._stock_loaded = True
        self._stock_render()

    def stock_consumption_dialog(self):
        from tkinter import messagebox
        try:
            self._ensure_stock_for_consumption()
        except Exception as exc:
            return self._message("Bestand konnte nicht geladen werden", str(exc), True)
        name = self.stock_name.get()
        selected = self.tree.selection() if hasattr(self, "tree") else ()
        if selected:
            index = int(selected[0])
            if 0 <= index < len(self.entries):
                name = self._stock_material_name(self.entries[index])
                self.stock_name.set(name)
                self._stock_selected()
        elif not name and self.selected_index is not None and 0 <= self.selected_index < len(self.entries):
            name = self._stock_material_name(self.entries[self.selected_index]); self.stock_name.set(name); self._stock_selected()
        if not name:
            return self._message("Filament fehlt", "Bitte zuerst ein Filament auswählen.", True)
        has_spool = name in self.stock_data.get("spools", {})
        tk, ttk = self.tk, self.ttk
        win=tk.Toplevel(self.root);win.title("Verbrauch eintragen");win.transient(self.root);win.grab_set();win.resizable(False,False)
        frame=ttk.Frame(win,padding=12);frame.pack(fill="both",expand=True)
        unit=tk.StringVar(value="g"); amount=tk.StringVar(); note=tk.StringVar()
        entry = self.stock_materials.get(name, {})
        default_density = entry.get("base", {}).get("density") or entry.get("kvParam", {}).get("filament_density") or 1.24
        spool = self.stock_data.get("spools", {}).get(name, {})
        density=tk.StringVar(value=str(spool.get("density", default_density))); diameter=tk.StringVar(value="1.75")
        initial_weight=tk.StringVar(value=str(spool.get("total_g", 1000)))
        ttk.Label(frame,text="Filament: {}".format(name),wraplength=500).grid(row=0,column=0,columnspan=3,sticky="w",pady=4)
        row = 1
        if not has_spool:
            ttk.Label(frame,text="Anfangsgewicht der Spule (g)").grid(row=row,column=0,sticky="w",pady=4)
            ttk.Entry(frame,textvariable=initial_weight).grid(row=row,column=1,sticky="ew")
            row += 1
        ttk.Label(frame,text="Verbrauch").grid(row=row,column=0,sticky="w",pady=4);ttk.Entry(frame,textvariable=amount).grid(row=row,column=1,sticky="ew")
        ttk.Radiobutton(frame,text="Gramm",variable=unit,value="g").grid(row=row+1,column=0,sticky="w");ttk.Radiobutton(frame,text="Meter",variable=unit,value="m").grid(row=row+1,column=1,sticky="w")
        ttk.Label(frame,text="Dichte (g/cm³)").grid(row=row+2,column=0,sticky="w",pady=4);ttk.Entry(frame,textvariable=density).grid(row=row+2,column=1,sticky="ew")
        ttk.Label(frame,text="Durchmesser (mm)").grid(row=row+3,column=0,sticky="w",pady=4);ttk.Entry(frame,textvariable=diameter).grid(row=row+3,column=1,sticky="ew")
        ttk.Label(frame,text="Druckname / Notiz (optional)").grid(row=row+4,column=0,sticky="w",pady=4);ttk.Entry(frame,textvariable=note,width=42).grid(row=row+4,column=1,columnspan=2,sticky="ew")
        ttk.Label(frame,text="Datum wird automatisch gesetzt.").grid(row=row+5,column=0,columnspan=3,sticky="w",pady=4)
        def commit():
            try:
                value=_number(amount.get(),"Verbrauch",0,1000000)
                grams=value if unit.get()=="g" else meter_to_gram(value,_number(density.get(),"Dichte",0.000001,1000),_number(diameter.get(),"Durchmesser",0.000001,1000))
                starting = _number(initial_weight.get(), "Anfangsgewicht", 0.01, 100000) if not has_spool else None
                self._stock_record(name,grams,note.get(),initial_weight=starting,density=_number(density.get(),"Dichte",0.01,10))
                win.destroy()
            except Exception as exc: messagebox.showerror("Ungültiger Verbrauch",str(exc),parent=win)
        buttons=ttk.Frame(frame);buttons.grid(row=row+6,column=0,columnspan=3,sticky="e",pady=(10,0))
        ttk.Button(buttons,text="Abbrechen",command=win.destroy).pack(side="right",padx=4);ttk.Button(buttons,text="Eintragen",command=commit).pack(side="right",padx=4)

    def _stock_record(self,name,grams,note,initial_weight=None,density=1.24):
        from tkinter import messagebox
        previous = self.stock_data
        updated,result=record_consumption(self.stock_data,name,grams,note,initial_weight=initial_weight,density=density)
        self.stock_data=updated
        try:self._stock_persist()
        except Exception as exc:
            self.stock_data=previous
            return self._message("Verbrauch konnte nicht gespeichert werden",str(exc),True)
        self.stock_remaining.set(str(self.stock_data["spools"][name]["remaining_g"]))
        if result["applied_g"] < grams:
            messagebox.showwarning("Bestand aufgebraucht","Verbrauch ({:.2f} g) überschritt Restbestand ({:.2f} g). Bestand wurde auf 0 g begrenzt; volle Menge im Verlauf protokolliert.".format(grams,result["before_g"]),parent=self.root)
        else: self.status.set("Verbrauch {:.2f} g für {} gespeichert.".format(grams,name))

    def stock_undo(self):
        from tkinter import messagebox
        try:
            previous=self.stock_data
            updated,record=undo_last_consumption(previous)
            self.stock_data=updated
            try:self._stock_persist()
            except Exception:
                self.stock_data=previous
                raise
            if self.stock_name.get()==record["spool"]: self.stock_remaining.set(str(updated["spools"][record["spool"]]["remaining_g"]))
            self.status.set("Letzter Verbrauch ({:.2f} g) rückgängig gemacht.".format(record["grams"]))
        except Exception as exc: messagebox.showerror("Rückgängig fehlgeschlagen",str(exc),parent=self.root)

    def stock_correct(self):
        from tkinter import simpledialog
        val=simpledialog.askfloat("Restmenge korrigieren","Neue Restmenge in Gramm:",initialvalue=float(self.stock_remaining.get() or 0),minvalue=0,parent=self.root)
        if val is not None:self.stock_remaining.set(str(val));self.stock_save()

    def stock_new_spool(self):
        self.stock_remaining.set(self.stock_total.get()); self.stock_save()

    def _stock_mirror(self):
        # This opt-in only changes the in-memory DB; existing DB save remains an explicit user action.
        name=self.stock_name.get(); entry=self.stock_materials.get(name)
        if self.stock_mirror.get() and entry is not None and name in self.stock_data.get("spools",{}):
            spool=self.stock_data["spools"][name]
            entry.setdefault("kvParam",{})["filament_notes"]="Restmenge: {:.1f} g".format(float(spool.get("remaining_g",0)))
            self.status.set("Notizfeld lokal ergänzt; zur Übertragung separat ‚Änderungen auf Drucker speichern‘ wählen.")

    def install_tracker(self):
        client=None
        try:
            client=self._ssh(); cron="/etc/crontabs/root"; tracker="/mnt/UDISK/filament_tracker.py"
            # Verify cron file/path before changing anything and report unsupported firmware layouts.
            self._exec(client,"test -f {} && test -w {}".format(shlex.quote(cron),shlex.quote(cron)))
            sftp=client.open_sftp()
            try:
                local=os.path.join(os.path.dirname(__file__),"filament_tracker.py")
                if not os.path.exists(local):
                    import sys
                    local=os.path.join(getattr(sys,"_MEIPASS",os.path.dirname(__file__)),"filament_tracker.py")
                temp=tracker+".tmp"; sftp.put(local,temp)
                try:sftp.posix_rename(temp,tracker)
                except Exception as exc:raise RuntimeError("Tracker-Upload benötigt atomaren SFTP-posix_rename.") from exc
            finally:sftp.close()
            line="*/5 * * * * /usr/bin/python3 /mnt/UDISK/filament_tracker.py >> /mnt/UDISK/filament_tracker.log 2>&1"
            shell="grep -Fq {} {} || printf '%s\n' {} >> {}".format(shlex.quote(line),shlex.quote(cron),shlex.quote(line),shlex.quote(cron))
            self._exec(client,shell)
            self._message("Tracker installiert","{} hochgeladen und Cron-Eintrag ergänzt. Prüfen Sie auf dem Drucker, ob /usr/bin/python3 vorhanden ist.".format(tracker))
        except Exception as exc:self._message("Tracker-Installation fehlgeschlagen",str(exc),True)
        finally:
            if client:client.close()

    def _message(self, title, message, error=False):
        from tkinter import messagebox
        (messagebox.showerror if error else messagebox.showinfo)(title, message, parent=self.root)

    def _set_database(self, raw):
        data = json.loads(raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw)
        self.entries = validate_database(data)
        self.data, self.raw = data, raw.decode("utf-8-sig") if isinstance(raw, bytes) else raw
        self._refresh_name_lists()
        self.type_filter.set("Alle")
        self.nozzle_filter.set("Alle")
        self.refresh_list()
        self.status.set("Geladen: {} Filamente. Änderungen sind zunächst lokal.".format(len(self.entries)))
        self._refresh_stock_materials()

    def _refresh_name_lists(self):
        kinds = sorted({material_type(e) for e in self.entries if isinstance(e, dict) and material_type(e)}, key=str.casefold)
        self.edit_type_combo["values"] = kinds
        self.type_combo["values"] = ["Alle"] + kinds
        if self.type_filter.get() != "Alle" and self.type_filter.get() not in kinds:
            self.type_filter.set("Alle")

    def open_local(self):
        from tkinter import filedialog
        path = filedialog.askopenfilename(title="Materialdatenbank öffnen", filetypes=[("JSON-Dateien", "*.json"), ("Alle Dateien", "*.*")], parent=self.root)
        if path:
            try:
                with open(path, "rb") as f: raw = f.read()
                self._set_database(raw)
                self.status.set("Lokale Datei geladen: {}".format(path))
            except Exception as exc: self._message("Ladefehler", str(exc), True)

    def _ssh(self):
        try:
            import paramiko
        except ImportError as exc:
            raise RuntimeError("Paramiko fehlt. Installation: pip install -r requirements.txt") from exc
        if not self.password.get():
            raise ValueError("Bitte das Druckerpasswort eingeben; es wird nicht gespeichert.")
        try:
            port = int(self.port.get().strip())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError as exc:
            raise ValueError("Der SSH-Port muss eine Zahl zwischen 1 und 65535 sein.") from exc
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(hostname=self.host.get().strip(), port=port,
                           username=self.user.get().strip(), password=self.password.get(),
                           timeout=10, banner_timeout=10, auth_timeout=10,
                           look_for_keys=False, allow_agent=False)
        except Exception as exc:
            client.close()
            raise RuntimeError(self._friendly_connection_error(exc, port)) from exc
        return client

    @staticmethod
    def _friendly_connection_error(exc, port):
        try:
            import paramiko
        except ImportError:
            paramiko = None
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return "Zeitüberschreitung beim SSH-Verbindungsaufbau (10 Sekunden). Prüfen Sie Netzwerk, Drucker-IP und Port {}.".format(port)
        if paramiko and isinstance(exc, paramiko.AuthenticationException):
            return "SSH-Anmeldung fehlgeschlagen. Benutzer und Druckerpasswort prüfen. Das Passwort wird nicht gespeichert."
        if paramiko and isinstance(exc, getattr(paramiko, "NoValidConnectionsError", ())):
            return "Keine SSH-Verbindung möglich. Prüfen Sie, ob der Drucker erreichbar ist und SSH-Port {} geöffnet ist.".format(port)
        if isinstance(exc, OSError) and getattr(exc, "errno", None) in (111, 10061):
            return "Verbindung abgelehnt. Prüfen Sie, ob SSH auf Port {} am Drucker aktiviert ist.".format(port)
        return "SSH-Verbindung zu Port {} fehlgeschlagen: {}".format(port, exc)

    @staticmethod
    def _exec(client, command, input_bytes=None):
        stdin, stdout, stderr = client.exec_command(command, timeout=10)
        if input_bytes is not None:
            stdin.write(input_bytes)
            stdin.flush()
            stdin.channel.shutdown_write()
        out = stdout.read()
        err = stderr.read()
        code = stdout.channel.recv_exit_status()
        if code != 0:
            detail = err.decode("utf-8", "replace").strip() if isinstance(err, bytes) else str(err).strip()
            raise RuntimeError("Remote-Befehl fehlgeschlagen (Exit-Code {}): {}".format(code, detail or command))
        return out if isinstance(out, bytes) else str(out).encode("utf-8")

    @classmethod
    def _fallback_load(cls, client, remote):
        return cls._exec(client, "cat {}".format(shlex.quote(remote)))

    @classmethod
    def _fallback_save(cls, client, remote, payload):
        """Dropbear-kompatibles Speichern via cat/cp/mv, mit Prüfung vor Commit."""
        text = payload.decode("utf-8-sig") if isinstance(payload, bytes) else payload
        validate_database(json.loads(text))
        temp_remote = remote + ".tmp"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = remote + ".bak." + stamp
        suffix = 1
        while True:
            # test -e liefert 0, wenn dieser Backupname bereits belegt ist.
            stdin, stdout, stderr = client.exec_command("test -e {}".format(shlex.quote(backup)), timeout=10)
            code = stdout.channel.recv_exit_status()
            if code != 0:
                break
            backup = remote + ".bak.{}.{}".format(stamp, suffix)
            suffix += 1
        cls._exec(client, "cat > {}".format(shlex.quote(temp_remote)), payload.encode("utf-8") if isinstance(payload, str) else payload)
        # Remote-Übertragung prüfen, bevor das Original angefasst wird.
        staged = json.loads(cls._exec(client, "cat {}".format(shlex.quote(temp_remote))).decode("utf-8-sig"))
        validate_database(staged)
        # Backup anlegen, bevor die Originaldatei ersetzt wird.
        cls._exec(client, "cp {} {}".format(shlex.quote(remote), shlex.quote(backup)))
        cls._exec(client, "mv {} {}".format(shlex.quote(temp_remote), shlex.quote(remote)))
        confirmed = json.loads(cls._exec(client, "cat {}".format(shlex.quote(remote))).decode("utf-8-sig"))
        validate_database(confirmed)
        return backup

    def load_remote(self):
        client = None
        try:
            client = self._ssh()
            remote = self.remote_path.get().strip()
            try:
                sftp = client.open_sftp()
            except Exception as sftp_exc:
                raw = self._fallback_load(client, remote)
                self._set_database(raw)
                self.status.set("Per SSH-Kommando geladen (SFTP nicht verfügbar) von {}. Passwort wird nicht gespeichert.".format(self.host.get().strip()))
            else:
                try:
                    with sftp.open(remote, "rb") as f:
                        raw = f.read()
                finally:
                    sftp.close()
                self._set_database(raw)
                self.status.set("Per SFTP geladen von {}. Passwort wird nicht gespeichert.".format(self.host.get().strip()))
        except Exception as exc:
            self._message("Verbindung/Laden fehlgeschlagen", str(exc), True)
        finally:
            if client: client.close()

    def sort_by_column(self, column):
        if self.sort_column == column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_column = column
            self.sort_descending = False
        self._update_sort_headings()
        self.refresh_list()

    def _update_sort_headings(self):
        if not hasattr(self, "tree"):
            return
        for column, label in self.column_labels.items():
            indicator = (" ▼" if self.sort_descending else " ▲") if column == self.sort_column else ""
            self.tree.heading(column, text=label + indicator)

    def refresh_list(self):
        if not hasattr(self, "tree"):
            return
        selected = self.tree.selection()
        preserve_iid = selected[0] if selected else (str(self.selected_index) if self.selected_index is not None else None)
        self._refreshing_list = True
        self.tree.delete(*self.tree.get_children())
        if self.data is None:
            self._refreshing_list = False
            return
        needle = self.search.get().casefold().strip()
        kind = self.type_filter.get()
        nozzle_kind = self.nozzle_filter.get() if hasattr(self, "nozzle_filter") else "Alle"
        rows = []
        for i, entry in enumerate(self.entries):
            if not isinstance(entry, dict) or not isinstance(entry.get("base"), dict) or not isinstance(entry.get("kvParam"), dict): continue
            b = entry["base"]
            values = list(filament_row_values(entry))
            stock_name = self._stock_material_name(entry)
            spool = self.stock_data.get("spools", {}).get(stock_name, {})
            total = float(spool.get("total_g", 0) or 0); remaining = float(spool.get("remaining_g", 0) or 0)
            values[8] = "{:.1f}".format(remaining) if spool else ""
            values[9] = "{:.1f}%".format(remaining / total * 100) if spool and total else ""
            values = tuple(values)
            search_blob = " ".join([str(b.get(k, "")) for k in ("brand", "name", "meterialType")] + [values[2], values[3]]).casefold()
            if needle and needle not in search_blob: continue
            if kind != "Alle" and values[2] != kind: continue
            nozzles = values[7].split(", ") if values[7] else []
            if nozzle_kind != "Alle" and nozzle_kind not in nozzles: continue
            rows.append((str(i), values))
        if self.sort_column:
            rows = sort_filament_rows(rows, self.sort_column, self.sort_descending)
        for iid, values in rows:
            self.tree.insert("", "end", iid=iid, values=values)
        self._update_sort_headings()
        if preserve_iid is not None and self.tree.exists(preserve_iid):
            self.tree.selection_set(preserve_iid)
            self.tree.focus(preserve_iid)
            self.select_entry()
        self._refreshing_list = False

    def clear_edit_fields(self):
        self.edit_brand.set("")
        self.edit_name.set("")
        self.edit_type.set("")
        self.edit_pa.set("")
        self.edit_flow.set("")
        self.edit_color.set("")
        self.edit_nozzle.set("0.4")
        self.hex_color.set("")
        for var in self.edit_temperatures.values():
            var.set("")
        self.selected_index = None

    def delete_selected(self):
        from tkinter import messagebox
        selected = self.tree.selection()
        if not selected:
            self._message("Auswahl fehlt", "Bitte zuerst ein Filament in der Liste auswählen.", True)
            return
        if self.data is None:
            self._message("Datenbank fehlt", "Bitte zuerst eine Datenbank laden.", True)
            return
        try:
            index = int(selected[0])
            if not 0 <= index < len(self.entries):
                raise IndexError
            entry = self.entries[index]
            if not isinstance(entry, dict):
                raise ValueError("Der ausgewählte Eintrag ist ungültig.")
        except (ValueError, TypeError, IndexError):
            self._message("Auswahl ungültig", "Der ausgewählte Filamenteintrag ist nicht mehr verfügbar.", True)
            return
        base = entry.get("base", {})
        brand = str(base.get("brand", "")) if isinstance(base, dict) else ""
        name = str(base.get("name", "")) if isinstance(base, dict) else ""
        label = "{} — {}".format(brand or "(ohne Marke)", name or "(ohne Namen)")
        prompt = (
            "Soll dieser Eintrag aus der lokalen Datenbank entfernt werden?\n\n{}\n\n"
            "Die Änderung ist zunächst nur lokal. Auf dem Drucker wird das Filament erst gelöscht, "
            "wenn Sie anschließend „Änderungen auf Drucker speichern“ wählen."
        ).format(label)
        if not messagebox.askyesno("Filament löschen", prompt, parent=self.root):
            return
        try:
            delete_material(self.data, index)
            self.entries = self.data["result"]["list"]
            self.tree.selection_remove(*self.tree.selection())
            self.clear_edit_fields()
            self.refresh_list()
            self.status.set("Lokal gelöscht: {}. Auf dem Drucker erst nach „Änderungen auf Drucker speichern“ gelöscht.".format(label))
        except Exception as exc:
            self._message("Filament konnte nicht gelöscht werden", str(exc), True)

    def select_entry(self, _event=None):
        selected = self.tree.selection()
        if not selected: return
        self.selected_index = int(selected[0])
        e = self.entries[self.selected_index]
        colors = e.get("base", {}).get("colors", [])
        self.edit_brand.set(str(e.get("base", {}).get("brand", "")))
        self.edit_name.set(str(e.get("base", {}).get("name", "")))
        self.edit_type.set(material_type(e))
        if isinstance(colors, str): colors = [colors]
        color = str(colors[0]) if colors else "#ffffff"
        self.edit_pa.set(str(e.get("kvParam", {}).get("pressure_advance", "")))
        self.edit_flow.set(str(e.get("kvParam", {}).get("filament_flow_ratio", "")))
        available_nozzles = nozzle_diameters(e)
        self.edit_nozzle.set(available_nozzles[0] if available_nozzles else "0.4")
        for key, value in temperature_values(e).items():
            self.edit_temperatures[key].set("" if value is None else str(value))
        self.hex_color.set(color)
        match = next((name for name, hx in COLOR_NAMES.items() if hx.casefold() == color.casefold()), "")
        self.edit_color.set(match)

    def color_name_selected(self, _event=None):
        value = self.edit_color.get().strip()
        if value:
            try: self.hex_color.set(normalize_color(value))
            except ValueError: pass

    def update_swatch(self):
        if not hasattr(self, "swatch"): return
        value = self.hex_color.get().strip()
        try:
            hx = normalize_color(value)
            self.swatch.configure(bg=hx[:7], fg="white" if sum(int(hx[i:i+2], 16) for i in (1, 3, 5)) < 360 else "black")
        except ValueError: self.swatch.configure(bg="#dddddd")

    def pick_color(self):
        from tkinter import colorchooser
        result = colorchooser.askcolor(parent=self.root, title="Filamentfarbe auswählen")
        if result and result[1]:
            self.hex_color.set(result[1].lower())
            self.edit_color.set("")

    def apply_selected(self):
        if self.selected_index is None:
            self._message("Auswahl fehlt", "Bitte zuerst ein Filament in der Liste auswählen.", True); return
        try:
            e = self.entries[self.selected_index]
            brand, name, kind = self.edit_brand.get().strip(), self.edit_name.get().strip(), self.edit_type.get().strip()
            if not brand or not name:
                raise ValueError("Marke und Name dürfen nicht leer sein.")
            old_kind = material_type(e)
            apply_edit(e, self.edit_pa.get(), self.edit_flow.get(), self.hex_color.get(), {key: var.get() for key, var in self.edit_temperatures.items()}, self.edit_nozzle.get())
            rename_material(e, brand=brand, name=name, kind=kind)
            if self.type_filter.get() == old_kind and old_kind != kind:
                self.type_filter.set(kind if kind in {material_type(item) for item in self.entries} else "Alle")
            self._refresh_name_lists()
            self.refresh_list()
            iid = str(self.selected_index)
            if self.tree.exists(iid):
                self.tree.selection_set(iid)
                self.tree.focus(iid)
                self.select_entry()
            else:
                self.tree.selection_remove(*self.tree.selection())
                self.selected_index = None
            self.status.set("Eintrag lokal geändert; zum Drucker übertragen, um ihn zu speichern.")
        except Exception as exc: self._message("Ungültige Eingabe", str(exc), True)

    def rename_all_dialog(self, field):
        if self.data is None:
            self._message("Datenbank fehlt", "Bitte zuerst eine Datenbank laden.", True); return
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        if field == "brand":
            values = sorted({str(e.get("base", {}).get("brand", "")) for e in self.entries if isinstance(e, dict) and str(e.get("base", {}).get("brand", "")).strip()}, key=str.casefold)
            title, label = "Marke umbenennen (alle)", "Alte Marke"
        else:
            values = sorted({material_type(e) for e in self.entries if isinstance(e, dict) and material_type(e)}, key=str.casefold)
            title, label = "Typ umbenennen (alle)", "Alter Typ"
        if not values:
            self._message(title, "Keine Werte zum Umbenennen vorhanden.", True); return
        win = tk.Toplevel(self.root); win.title(title); win.transient(self.root); win.grab_set()
        outer = ttk.Frame(win, padding=14); outer.pack(fill="both", expand=True)
        ttk.Label(outer, text=label).grid(row=0, column=0, sticky="w", pady=5)
        old_var, new_var = tk.StringVar(value=values[0]), tk.StringVar()
        ttk.Combobox(outer, textvariable=old_var, state="readonly", values=values, width=34).grid(row=0, column=1, sticky="ew", pady=5)
        ttk.Label(outer, text="Neuer Name").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(outer, textvariable=new_var, width=36).grid(row=1, column=1, sticky="ew", pady=5)
        outer.columnconfigure(1, weight=1)
        def commit():
            old, new = old_var.get(), new_var.get().strip()
            if not new:
                messagebox.showerror(title, "Der neue Name darf nicht leer sein.", parent=win); return
            if new == old:
                messagebox.showerror(title, "Alter und neuer Name sind identisch.", parent=win); return
            if field == "brand":
                count = sum(1 for e in self.entries if isinstance(e, dict) and str(e.get("base", {}).get("brand", "")) == old)
            else:
                count = sum(1 for e in self.entries if isinstance(e, dict) and material_type(e) == old)
            if count == 0:
                messagebox.showinfo(title, "Keine betroffenen Einträge.", parent=win); return
            if not messagebox.askyesno(title, "{} Einträge werden von „{}“ in „{}“ umbenannt.\n\nLokal fortfahren?".format(count, old, new), parent=win):
                return
            try:
                rename_all(self.entries, field, old, new)
                if field == "kind" and self.type_filter.get() == old:
                    self.type_filter.set(new)
                selected = self.tree.selection()
                self._refresh_name_lists()
                self.refresh_list()
                if selected and self.tree.exists(selected[0]):
                    self.tree.selection_set(selected[0]); self.tree.focus(selected[0]); self.select_entry()
                self.status.set("{} Einträge lokal umbenannt; zum Drucker übertragen, um zu speichern.".format(count))
                win.destroy()
            except Exception as exc:
                messagebox.showerror(title, str(exc), parent=win)
        buttons = ttk.Frame(outer); buttons.grid(row=2, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Abbrechen", command=win.destroy).pack(side="right", padx=4)
        ttk.Button(buttons, text="Umbenennen…", command=commit).pack(side="right", padx=4)

    def _filament_context_menu(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        menu = self.tk.Menu(self.root, tearoff=False)
        menu.add_command(label="Filament kopieren…", command=self.duplicate_selected)
        menu.add_command(label="Verbrauch eintragen…", command=self.stock_consumption_dialog)
        menu.add_command(label="Letzten Verbrauch rückgängig", command=self.stock_undo)
        menu.tk_popup(event.x_root, event.y_root)

    def duplicate_selected(self):
        if self.selected_index is None:
            self._message("Auswahl fehlt", "Bitte zuerst ein Filament in der Liste auswählen.", True)
            return
        try:
            self.new_material(source_index=self.selected_index)
        except Exception as exc:
            self._message("Kopieren fehlgeschlagen", str(exc), True)

    def new_material(self, source_index=None):
        if self.data is None:
            self._message("Datenbank fehlt", "Bitte zuerst eine Datenbank per SFTP laden oder lokal öffnen.", True); return
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        source = self.entries[source_index] if source_index is not None and 0 <= source_index < len(self.entries) else None
        win = tk.Toplevel(self.root); win.title("Filament kopieren und bearbeiten" if source is not None else "Neues Filament anlegen"); win.transient(self.root); win.grab_set()
        win.geometry("620x700")
        outer = ttk.Frame(win, padding=12); outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, highlightthickness=0); scroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        form = ttk.Frame(canvas); form.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=form, anchor="nw"); canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True); scroll.pack(side="right", fill="y")
        vars = {}
        def field(row, label, key, default=""):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
            var = tk.StringVar(value=str(default if default is not None else "")); vars[key] = var
            ent = ttk.Entry(form, textvariable=var, width=34); ent.grid(row=row, column=1, sticky="ew", pady=4)
            return ent
        brands = sorted({str(e.get("base", {}).get("brand", "")) for e in self.entries if isinstance(e, dict) and e.get("base", {}).get("brand")}, key=str.casefold)
        kinds = sorted({material_type(e) for e in self.entries if isinstance(e, dict) and material_type(e)}, key=str.casefold)
        row = 0
        ttk.Label(form, text="Marke").grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        vars["brand"] = tk.StringVar(value=str(source.get("base", {}).get("brand", "")) if source else ""); ttk.Combobox(form, textvariable=vars["brand"], values=sorted(set(brands) | set(VENDORS), key=str.casefold), width=32).grid(row=row, column=1, sticky="ew", pady=4); row += 1
        suggested_name = (str(source.get("base", {}).get("name", "Filament")) + " (Kopie)") if source else ""
        field(row, "Filamentname", "name", suggested_name); row += 1
        ttk.Label(form, text="Materialtyp (z. B. PLA, PETG)").grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        vars["kind"] = tk.StringVar(value=material_type(source) if source else ""); type_combo = ttk.Combobox(form, textvariable=vars["kind"], values=sorted(set(kinds) | set(MATERIALS), key=str.casefold), width=32); type_combo.grid(row=row, column=1, sticky="ew", pady=4); row += 1
        source_colors = source.get("base", {}).get("colors", ["#ffffff"]) if source else ["weiss"]
        if isinstance(source_colors, str): source_colors = [source_colors]
        field(row, "Farbe(n), Namen/Hex kommasepariert", "colors", ", ".join(str(x) for x in source_colors)); row += 1
        ttk.Label(form, text="Düse (mm)").grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        vars["nozzle"] = tk.StringVar(value=(nozzle_diameters(source) or ["0.4"])[0] if source else "0.4")
        nozzle_combo = ttk.Combobox(form, textvariable=vars["nozzle"], state="readonly", values=NOZZLE_DIAMETERS, width=32)
        nozzle_combo.grid(row=row, column=1, sticky="ew", pady=4); row += 1
        template_fields = [("nozzle_temperature_range_low", "Anfangs-/Min-Temperatur (°C)"), ("nozzle_temperature_initial_layer", "First-Layer-Temperatur (°C)"), ("nozzle_temperature", "Normal-Print-Temperatur (°C)"), ("nozzle_temperature_range_high", "Maximal-Temperatur (°C)"), ("bed_temperature", "Bett (°C)"), ("bed_temperature_initial_layer", "Bett erste Schicht (°C)"), ("dryingTemp", "Trocknungstemperatur (°C)"), ("dryingTime", "Trocknungszeit (Stunden)"), ("pa", "PA (0–1.0)"), ("flow", "Flow (0.5–1.5)")]
        key_map = {"bed_temperature": "hot_plate_temp", "bed_temperature_initial_layer": "hot_plate_temp_initial_layer", "dryingTemp": "dryingTemp", "dryingTime": "dryingTime", "pa": "pressure_advance", "flow": "filament_flow_ratio"}
        suggested_defaults = {}
        source_defaults = {}
        if source:
            source_temps = temperature_values(source)
            source_kv, source_base = source.get("kvParam", {}), source.get("base", {})
            source_defaults = {key: source_temps.get(key, "") for key in TEMPERATURE_FIELDS}
            source_defaults.update({"bed_temperature": source_kv.get("hot_plate_temp", ""), "bed_temperature_initial_layer": source_kv.get("hot_plate_temp_initial_layer", ""), "dryingTemp": source_base.get("dryingTemp", ""), "dryingTime": source_base.get("dryingTime", ""), "pa": source_kv.get("pressure_advance", ""), "flow": source_kv.get("filament_flow_ratio", "")})
        def fill_defaults(_event=None):
            t = next((e for e in self.entries if material_type(e).casefold() == vars["kind"].get().strip().casefold() and str(e.get("base", {}).get("brand", "")).casefold() == "generic" and vars["nozzle"].get() in nozzle_diameters(e)), None)
            if t is None: t = next((e for e in self.entries if material_type(e).casefold() == vars["kind"].get().strip().casefold() and str(e.get("base", {}).get("brand", "")).casefold() == "generic"), None)
            if t is None: t = next((e for e in self.entries if material_type(e).casefold() == vars["kind"].get().strip().casefold()), None)
            if t:
                for key, _label in template_fields:
                    if key in TEMPERATURE_FIELDS:
                        value = temperature_values(t).get(key, "")
                    else:
                        obj, k = (t.get("base", {}), key) if key in ("dryingTemp", "dryingTime") else (t.get("kvParam", {}), key_map.get(key, key))
                        value = obj.get(k, "")
                    proposed = "" if value is None else str(value)
                    current = vars[key].get().strip()
                    if source and not current and source_defaults.get(key) not in (None, ""):
                        proposed = str(source_defaults[key])
                    if not current or current == suggested_defaults.get(key):
                        vars[key].set(proposed)
                    suggested_defaults[key] = proposed
        type_combo.bind("<<ComboboxSelected>>", fill_defaults)
        type_combo.bind("<FocusOut>", fill_defaults)
        nozzle_combo.bind("<<ComboboxSelected>>", fill_defaults)
        for key, label in template_fields:
            field(row, label, key); row += 1
        ttk.Label(form, text="Temperaturen: ganze Zahlen von 150 bis 450 °C; Min ≤ Normal ≤ Max, First Layer innerhalb Min..Max.", wraplength=480).grid(row=row, column=0, columnspan=2, sticky="w", pady=8)
        buttons = ttk.Frame(form); buttons.grid(row=row+1, column=0, columnspan=2, sticky="e", pady=8)
        def save_new():
            try:
                fields = {k: v.get().strip() for k, v in vars.items() if k not in ("brand", "name", "kind", "colors", "nozzle")}
                for k, v in list(fields.items()):
                    if v == "": fields.pop(k)
                if source is None:
                    created = create_material(self.data, vars["brand"].get(), vars["name"].get(), vars["kind"].get(), vars["colors"].get().split(","), fields, vars["nozzle"].get())
                else:
                    created = duplicate_material(self.data, source_index, vars["name"].get())
                    committed_name = created["base"]["name"]
                    apply_edit(created, fields.get("pa"), fields.get("flow"), vars["colors"].get().split(","), {key: fields.get(key) for key in TEMPERATURE_FIELDS}, vars["nozzle"].get())
                    rename_material(created, brand=vars["brand"].get(), name=committed_name, kind=vars["kind"].get())
                    kv, base = created["kvParam"], created["base"]
                    kv["filament_vendor"], kv["filament_type"] = base["brand"], base["meterialType"]
                    for form_key, target in (("bed_temperature", "hot_plate_temp"), ("bed_temperature_initial_layer", "hot_plate_temp_initial_layer")):
                        if fields.get(form_key) not in (None, ""): kv[target] = format(float(fields[form_key].replace(",", ".")), ".12g")
                    for key in ("dryingTemp", "dryingTime"):
                        if fields.get(key) not in (None, ""): base[key] = int(float(fields[key].replace(",", ".")))
                    self.data["result"]["list"].append(created)
                    if self.data["result"].get("count") is not None: self.data["result"]["count"] = len(self.data["result"]["list"])
                    self.entries = self.data["result"]["list"]
                self._refresh_name_lists()
                self.refresh_list(); self.status.set(("Filament kopiert" if source is not None else "Neues Filament lokal angelegt") + ": {} — {}".format(created["base"]["brand"], created["base"]["name"]))
                win.destroy()
            except Exception as exc: messagebox.showerror("Filament konnte nicht angelegt werden", str(exc), parent=win)
        ttk.Button(buttons, text="Abbrechen", command=win.destroy).pack(side="right", padx=4)
        ttk.Button(buttons, text="Anlegen (lokal)", command=save_new).pack(side="right", padx=4)
        fill_defaults()

    def _save_confirmation(self):
        """Bestätigungsdialog mit optionalem Neustart; None bedeutet Abbruch."""
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        win.title("Datenbank speichern")
        win.transient(self.root)
        win.resizable(False, False)
        win.grab_set()
        restart = tk.BooleanVar(value=True)
        ttk.Label(win, text=(
            "Die Datenbank wird auf dem Drucker gespeichert.\n"
            "Wenn der Neustart aktiviert ist, werden laufende Drucke abgebrochen.\n"
            "Vor dem Überschreiben wird ein Zeitstempel-Backup erstellt."
        ), justify="left", wraplength=440).pack(anchor="w", padx=18, pady=(16, 8))
        ttk.Checkbutton(win, text="Drucker nach dem Speichern neu starten",
                        variable=restart).pack(anchor="w", padx=18, pady=6)
        result = {"accepted": None, "restart": True}

        def finish(accepted):
            result["accepted"] = accepted
            result["restart"] = bool(restart.get())
            win.destroy()

        buttons = ttk.Frame(win)
        buttons.pack(fill="x", padx=14, pady=(8, 14))
        ttk.Button(buttons, text="Abbrechen", command=lambda: finish(False)).pack(side="right", padx=4)
        ttk.Button(buttons, text="Speichern", command=lambda: finish(True)).pack(side="right", padx=4)
        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        self.root.wait_window(win)
        if result["accepted"] is not True:
            return None
        return result["restart"]

    def _warn_if_print_running(self):
        from tkinter import messagebox
        state = _query_print_state(self.host.get().strip(), timeout=2)
        if state is True:
            return messagebox.askyesno(
                "Druck läuft",
                "Moonraker meldet einen laufenden oder pausierten Druck.\n\n"
                "Ein Neustart bricht diesen Druck ab. Möchten Sie trotzdem mit dem Speichern fortfahren?",
                parent=self.root)
        if state is None:
            messagebox.showwarning(
                "Druckstatus nicht verfügbar",
                "Der Druckstatus konnte über Moonraker nicht geprüft werden. "
                "Sie können trotzdem fortfahren; ein Neustart kann laufende Drucke abbrechen.",
                parent=self.root)
        return True

    def save_remote(self):
        if self.data is None or self.raw is None:
            self._message("Datenbank fehlt", "Bitte zuerst eine Datenbank laden.", True); return
        from tkinter import messagebox
        reboot_after_save = self._save_confirmation()
        if reboot_after_save is None:
            return
        if reboot_after_save and not self._warn_if_print_running():
            return
        client = None; local_name = None
        try:
            payload = serialize_database(self.data, self.raw)
            client = self._ssh()
            remote = self.remote_path.get().strip()
            fallback_reason = None
            try:
                sftp = client.open_sftp()
            except Exception as exc:
                fallback_reason = str(exc)
                backup = self._fallback_save(client, remote, payload)
            else:
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                backup = remote + ".bak." + stamp
                temp_remote = remote + ".tmp." + stamp
                with tempfile.NamedTemporaryFile(delete=False, suffix=".json") as tmp:
                    tmp.write(payload); local_name = tmp.name
                try:
                    try:
                        sftp.stat(backup)
                        n = 1
                        while True:
                            candidate = backup + "." + str(n)
                            try: sftp.stat(candidate); n += 1
                            except OSError: backup = candidate; break
                    except OSError: pass
                    sftp.get(remote, local_name + ".orig")
                    sftp.put(local_name + ".orig", backup)
                    sftp.put(local_name, temp_remote)
                    try:
                        sftp.posix_rename(temp_remote, remote)
                    except (AttributeError, IOError, OSError) as exc:
                        try: sftp.remove(temp_remote)
                        except OSError: pass
                        raise RuntimeError("Server unterstützt den erforderlichen atomaren posix_rename nicht; Originaldatei blieb erhalten.") from exc
                    with sftp.open(remote, "rb") as check:
                        confirmed = json.loads(check.read().decode("utf-8-sig"))
                    validate_database(confirmed)
                finally:
                    sftp.close()
            self.raw = payload.decode("utf-8")
            if fallback_reason is not None:
                saved_message = (
                    "SFTP nicht verfügbar; Fallback über SSH-Kommandos verwendet.\n"
                    "Datenbank geschrieben und JSON geprüft.\nBackup: {}"
                ).format(backup)
            else:
                saved_message = "Datenbank geschrieben und JSON geprüft.\nBackup: {}".format(backup)
            try:
                restart_path = _maybe_reboot_after_save(
                    True, reboot_after_save,
                    lambda: _issue_reboot(client, timeout=3))
            except Exception as reboot_exc:
                self.status.set("Gespeichert; Neustartbefehl fehlgeschlagen (Details im Dialog).")
                messagebox.showwarning(
                    "Gespeichert, Neustart fehlgeschlagen",
                    saved_message + "\n\nNeustartbefehl fehlgeschlagen: {}".format(reboot_exc),
                    parent=self.root)
                return
            if restart_path:
                self.status.set("Gespeichert, Drucker startet neu…")
                self._message("Speichern erfolgreich", saved_message + "\n\nNeustartbefehl per SSH gesendet ({}).".format(restart_path))
            else:
                self.status.set("Gespeichert. Backup auf Drucker: {}".format(backup))
                self._message("Speichern erfolgreich", saved_message)
        except Exception as exc:
            self._message("Speichern fehlgeschlagen", str(exc), True)
        finally:
            if client: client.close()
            if local_name:
                for path in (local_name, local_name + ".orig"):
                    try: os.unlink(path)
                    except OSError: pass


def main():
    import tkinter as tk
    root = tk.Tk()
    FilamentApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
