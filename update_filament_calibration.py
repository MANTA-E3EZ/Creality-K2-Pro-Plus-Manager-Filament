#!/usr/bin/env python3
"""Update pressure advance and flow calibration in a Creality filament JSON database."""

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from filament_core import COLOR_NAMES, TEMPERATURE_FIELDS, TEMPERATURE_LABELS, normalize_color, temperature_values, validate_temperatures

DEFAULT_DB = "/mnt/UDISK/creality/userdata/box/material_database.json"
NUMBER = r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"


def parse_args():
    parser = argparse.ArgumentParser(
        description="Schreibt PA-/Flow-Kalibrierwerte in eine Creality-Filamentdatenbank."
    )
    target = parser.add_mutually_exclusive_group(required=False)
    target.add_argument("--name", help="Filamentname (Vergleich ohne Beachtung der Groß-/Kleinschreibung)")
    target.add_argument("--id", dest="material_id", help="Filament-ID")
    parser.add_argument("--menu", action="store_true", help="Interaktiven Hauptmenümodus starten")
    parser.add_argument("--new", dest="new_mode", action="store_true", help="Interaktiv ein neues Filament anlegen")
    parser.add_argument("--pa", type=float, help="Pressure Advance (0 bis 1.0)")
    parser.add_argument("--flow", type=float, help="Flow ratio (0.5 bis 1.5)")
    parser.add_argument("--from-log", metavar="DATEI", help="PA/Flow aus Klipper-Log oder Console-Ausgabe lesen")
    parser.add_argument("--db", default=DEFAULT_DB, help="JSON-Datenbank (Default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true", help="Nur Vorschau ausgeben, keine Datei ändern")
    parser.add_argument("--all", action="store_true", help="Bei mehreren Treffern alle passenden Einträge ändern")
    parser.add_argument("--yes", action="store_true", help="Änderungen aus Log ohne Rückfrage anwenden")
    args = parser.parse_args()

    if (args.menu or args.new_mode) and (args.name is not None or args.material_id is not None or args.pa is not None or
                      args.flow is not None or args.from_log or args.all or args.yes or args.dry_run):
        parser.error("--menu/--new kann nicht mit CLI-Ziel- oder Änderungsoptionen kombiniert werden.")
    if args.menu and args.new_mode:
        parser.error("--menu und --new können nicht gemeinsam verwendet werden.")
    if args.name is None and args.material_id is None:
        if args.pa is not None or args.flow is not None or args.from_log or args.all or args.yes or args.dry_run:
            parser.error("CLI-Änderungen benötigen --name oder --id.")
        if not args.new_mode:
            args.menu = True
    else:
        if args.from_log:
            if args.pa is not None or args.flow is not None:
                parser.error("--from-log kann nicht mit --pa/--flow kombiniert werden.")
            if args.yes is False and not args.dry_run and not sys.stdin.isatty():
                parser.error("Log-Anwendung ohne interaktive Bestätigung benötigt --yes (oder --dry-run).")
        else:
            if args.pa is None or args.flow is None:
                parser.error("Bitte --pa und --flow gemeinsam angeben oder --from-log verwenden.")
            if args.yes:
                parser.error("--yes ist nur zusammen mit --from-log sinnvoll.")
    return args


def validate_values(pa, flow):
    if not 0 <= pa <= 1.0:
        raise ValueError("PA außerhalb des zulässigen Bereichs 0 bis 1.0; Abbruch.")
    if not 0.5 <= flow <= 1.5:
        raise ValueError("Flow außerhalb des zulässigen Bereichs 0.5 bis 1.5; Abbruch.")


def extract_log_values(path):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ValueError("Logdatei kann nicht gelesen werden: {}".format(exc))

    pa_patterns = [
        re.compile(r"\bpressure_advance\s*[:= ]\s*" + NUMBER, re.I),
        re.compile(r"\bSET_PRESSURE_ADVANCE\b[^\r\n]*?\bADVANCE\s*=\s*" + NUMBER, re.I),
        re.compile(r"\bM900\b[^\r\n]*?\bK\s*" + NUMBER, re.I),
    ]
    flow_pattern = re.compile(
        r"\b(?:flow_ratio|filament_flow_ratio)\s*[:= ]\s*" + NUMBER, re.I
    )
    matches = []
    for pattern in pa_patterns:
        matches.extend((m.start(), float(m.group(1)), m.group(0)) for m in pattern.finditer(text))
    pa = max(matches, key=lambda x: x[0]) if matches else None
    flows = [(m.start(), float(m.group(1)), m.group(0)) for m in flow_pattern.finditer(text)]
    flow = max(flows, key=lambda x: x[0]) if flows else None
    if pa is None or flow is None:
        absent = []
        if pa is None:
            absent.append("PA (pressure_advance, SET_PRESSURE_ADVANCE oder M900 K)")
        if flow is None:
            absent.append("Flow (flow_ratio oder filament_flow_ratio)")
        raise ValueError("Keine vollständigen Kalibrierwerte gefunden; fehlt: {}.".format(", ".join(absent)))
    return pa, flow


def walk_entries(node, path="$", seen=None):
    if seen is None:
        seen = set()
    if isinstance(node, dict):
        if isinstance(node.get("base"), dict) and isinstance(node.get("kvParam"), dict):
            yield path, node
        for key, value in node.items():
            yield from walk_entries(value, "{}.{}".format(path, key), seen)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk_entries(value, "{}[{}]".format(path, index), seen)


def id_values(entry):
    candidates = {"id", "filament_id", "material_id", "uuid"}
    def visit(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key.casefold() in candidates and not isinstance(value, (dict, list)):
                    yield str(value)
                yield from visit(value)
        elif isinstance(obj, list):
            for value in obj:
                yield from visit(value)
    return set(visit(entry))


def detect_indent(raw):
    # Infer indentation width from the first indented JSON property; fall back to 2.
    match = re.search(r"\n( +)\S", raw)
    return len(match.group(1)) if match else 2


def load_database(db_path):
    try:
        raw = db_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except OSError as exc:
        raise ValueError("Datenbank kann nicht gelesen werden: {}".format(exc))
    except ValueError as exc:
        raise ValueError("Datenbank enthält ungültiges JSON: {}".format(exc))
    if not isinstance(data, dict) or not isinstance(data.get("result"), dict) or not isinstance(data["result"].get("list"), list):
        raise ValueError("Datenbankstruktur ungültig: result.list fehlt oder ist keine Liste.")
    return raw, data


def current_value(entry, key):
    return entry.get("kvParam", {}).get(key, "<nicht vorhanden>")


def save_updates(db_path, raw, data, changes, dry_run=False):
    original_count = data.get("result", {}).get("count")
    indent = detect_indent(raw)
    newline = "\r\n" if "\r\n" in raw else "\n"
    expected = {}
    temperature_expected = {}
    for change in changes:
        path, entry, pa, flow = change[:4]
        temperatures = change[4] if len(change) > 4 else None
        kv = entry["kvParam"]
        before_pa = kv.get("pressure_advance", "<nicht vorhanden>")
        before_flow = kv.get("filament_flow_ratio", "<nicht vorhanden>")
        if pa is not None:
            kv["pressure_advance"] = format(pa, ".12g")
            kv["enable_pressure_advance"] = "1"
        if flow is not None:
            kv["filament_flow_ratio"] = format(flow, ".12g")
        expected[path] = (pa, flow)
        if temperatures:
            parsed, _ = validate_temperatures(temperatures, temperature_values(entry))
            for key, value in parsed.items():
                kv[key] = value
            if "nozzle_temperature_range_low" in parsed:
                entry["base"]["minTemp"] = int(parsed["nozzle_temperature_range_low"])
            if "nozzle_temperature_range_high" in parsed:
                entry["base"]["maxTemp"] = int(parsed["nozzle_temperature_range_high"])
            temperature_expected[path] = dict(parsed)
            print("  Temperaturen aktualisiert: {}".format(", ".join("{} {} °C".format(TEMPERATURE_LABELS[k], kv[k]) for k in parsed)))
        print("{} — {}: PA {} → {}; Flow {} → {}".format(
            path, entry.get("base", {}).get("name", "<ohne Name>"), before_pa,
            kv.get("pressure_advance", "<nicht vorhanden>"), before_flow,
            kv.get("filament_flow_ratio", "<nicht vorhanden>")))

    if original_count is not None and data["result"].get("count") != original_count:
        raise ValueError("Datensatzanzahl wurde unerwartet verändert; Abbruch.")
    serialized = json.dumps(data, ensure_ascii=False, indent=indent) + newline
    parsed = json.loads(serialized)
    if original_count is not None and parsed["result"].get("count") != original_count:
        raise ValueError("count-Prüfung vor dem Schreiben fehlgeschlagen; Abbruch.")
    if dry_run:
        print("Dry-run: keine Datei und kein Backup geschrieben.")
        return

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = Path(str(db_path) + ".bak." + stamp)
    suffix = 1
    while backup.exists():
        backup = Path(str(db_path) + ".bak." + stamp + "." + str(suffix))
        suffix += 1
    shutil.copy2(str(db_path), str(backup))
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix="." + db_path.name + ".", suffix=".tmp", dir=str(db_path.parent))
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as tmp:
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(temp_name, db_path.stat().st_mode)
        os.replace(temp_name, str(db_path))
        temp_name = None
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)

    with db_path.open("r", encoding="utf-8") as check_file:
        checked = json.load(check_file)
    checked_entries = dict(walk_entries(checked))
    for path, values in expected.items():
        kv = checked_entries[path]["kvParam"]
        pa, flow = values
        if pa is not None and (kv.get("pressure_advance") != format(pa, ".12g") or kv.get("enable_pressure_advance") != "1"):
            raise ValueError("Nachträgliche PA-Inhaltsprüfung fehlgeschlagen.")
        if flow is not None and kv.get("filament_flow_ratio") != format(flow, ".12g"):
            raise ValueError("Nachträgliche Flow-Inhaltsprüfung fehlgeschlagen.")
        if path in temperature_expected:
            for key, value in temperature_expected[path].items():
                if kv.get(key) != value:
                    raise ValueError("Nachträgliche Temperatur-Inhaltsprüfung fehlgeschlagen: {}.".format(TEMPERATURE_LABELS[key]))
            base = checked_entries[path]["base"]
            low = temperature_expected[path].get("nozzle_temperature_range_low")
            high = temperature_expected[path].get("nozzle_temperature_range_high")
            if low not in (None, "") and base.get("minTemp") != int(low):
                raise ValueError("Nachträgliche minTemp-Prüfung fehlgeschlagen.")
            if high not in (None, "") and base.get("maxTemp") != int(high):
                raise ValueError("Nachträgliche maxTemp-Prüfung fehlgeschlagen.")
    if original_count is not None and checked["result"].get("count") != original_count:
        raise ValueError("count hat sich nach dem Schreiben verändert.")
    print("Erfolgreich geschrieben. Backup: {}".format(backup))
    print("JSON-Validierung und count-Prüfung erfolgreich.")


def save_database(db_path, raw, data):
    """Validiert, sichert und ersetzt die Datenbank atomar."""
    indent = detect_indent(raw)
    newline = "\r\n" if "\r\n" in raw else "\n"
    serialized = json.dumps(data, ensure_ascii=False, indent=indent) + newline
    parsed = json.loads(serialized)
    if not isinstance(parsed.get("result", {}).get("list"), list):
        raise ValueError("JSON-Validierung vor dem Schreiben fehlgeschlagen.")
    if parsed["result"].get("count") is not None and parsed["result"]["count"] != len(parsed["result"]["list"]):
        raise ValueError("count stimmt nicht mit der Anzahl der Einträge überein.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = Path(str(db_path) + ".bak." + stamp)
    suffix = 1
    while backup.exists():
        backup = Path(str(db_path) + ".bak." + stamp + "." + str(suffix))
        suffix += 1
    shutil.copy2(str(db_path), str(backup))
    temp_name = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix="." + db_path.name + ".", suffix=".tmp", dir=str(db_path.parent))
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as tmp:
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(temp_name, db_path.stat().st_mode)
        os.replace(temp_name, str(db_path))
        temp_name = None
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)
    with db_path.open("r", encoding="utf-8") as check_file:
        checked = json.load(check_file)
    if not isinstance(checked.get("result", {}).get("list"), list):
        raise ValueError("Nachträgliche JSON-Prüfung fehlgeschlagen.")
    if checked["result"].get("count") is not None and checked["result"]["count"] != len(checked["result"]["list"]):
        raise ValueError("count stimmt nach dem Schreiben nicht.")
    print("Erfolgreich geschrieben. Backup: {}".format(backup))
    print("JSON-Validierung und count-Prüfung erfolgreich.")


def entry_type(entry):
    return str(entry.get("base", {}).get("meterialType") or entry.get("kvParam", {}).get("filament_type", "")).strip()


def hex_colors(entry):
    value = entry.get("base", {}).get("colors", [])
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(color) for color in value]


def valid_hex_color(value):
    try:
        normalize_color(value)
        return True
    except ValueError:
        return False


def parse_colors(text):
    return [normalize_color(part.strip()) for part in text.split(",") if part.strip()]


def prompt_colors(defaults):
    default_text = ",".join(defaults) if defaults else "#ffffff"
    while True:
        text = input("Farbe(n) Name (DE/EN) oder Hex, kommagetrennt [{}]: ".format(default_text)).strip()
        if not text:
            return list(defaults) if defaults else ["#ffffff"]
        colors = [part.strip() for part in text.split(",")]
        try:
            normalized = parse_colors(text)
            if normalized:
                return normalized
        except ValueError:
            pass
        print("Ungültige Farbe; Farbnamen (DE/EN) oder #RRGGBB verwenden; mehrere durch Komma trennen.")


def prompt_number(label, default, minimum, maximum, integer=False):
    while True:
        text = input("{} ({}): ".format(label, display_value(default))).strip()
        if not text:
            text = str(default)
        try:
            value = float(text.replace(",", "."))
        except (ValueError, AttributeError):
            print("Bitte eine Zahl eingeben.")
            continue
        if value < minimum or value > maximum:
            print("Wert muss zwischen {} und {} liegen.".format(minimum, maximum))
            continue
        return int(value) if integer else value


def prompt_temperatures(defaults, existing=None):
    """Prompt for the four nozzle temperature values with cross-field validation."""
    values = {}
    labels = TEMPERATURE_LABELS
    for key in TEMPERATURE_FIELDS:
        default = defaults.get(key)
        if default in (None, ""):
            default = {"nozzle_temperature_range_low": 190, "nozzle_temperature_initial_layer": 200,
                       "nozzle_temperature": 200, "nozzle_temperature_range_high": 240}[key]
        while True:
            text = input("{} ({} °C): ".format(labels[key], default)).strip() or str(default)
            try:
                values[key] = text
                # Validate integer and plausibility immediately; ordering after all prompts.
                validate_temperatures({key: text}, {})
                break
            except ValueError as exc:
                print("Ungültige Temperatur: {}".format(exc))
    while True:
        try:
            parsed, _ = validate_temperatures(values, existing or {}, require_all=True)
            return {key: parsed.get(key, str(values[key]).strip()) for key in TEMPERATURE_FIELDS}
        except ValueError as exc:
            print("Ungültige Temperaturkombination: {}".format(exc))
            for key in TEMPERATURE_FIELDS:
                while True:
                    text = input("{} [{} °C]: ".format(labels[key], values[key])).strip() or values[key]
                    try:
                        validate_temperatures({key: text}, {})
                        values[key] = text
                        break
                    except ValueError as item_exc:
                        print("Ungültige Temperatur: {}".format(item_exc))


def choose_from_list(label, values, allow_free=True):
    for i, value in enumerate(values, 1):
        print("  {}) {}".format(i, value))
    while True:
        text = input("{} Nummer{}{}: ".format(label, ", oder freie Eingabe" if allow_free else "", "" )).strip()
        if allow_free and text and not text.isdigit():
            return text
        if text.isdigit() and 1 <= int(text) <= len(values):
            return values[int(text) - 1]
        if not values and allow_free and text:
            return text
        print("Ungültige Auswahl.")


def create_new_material(db_path, raw, data):
    entries = data["result"]["list"]
    valid = [e for e in entries if isinstance(e, dict) and isinstance(e.get("base"), dict) and isinstance(e.get("kvParam"), dict)]
    brands = sorted(set(str(e["base"].get("brand", "")).strip() for e in valid if e["base"].get("brand")))
    types = sorted(set(entry_type(e) for e in valid if entry_type(e)), key=lambda x: x.lower())
    brands.append("Neue Marke eingeben")
    brand_choice = choose_from_list("Marke", brands, False)
    if brand_choice == "Neue Marke eingeben":
        brand = input("Neue Marke: ").strip()
        if not brand:
            raise ValueError("Marke darf nicht leer sein.")
    else:
        brand = brand_choice
    name = input("Filamentname: ").strip()
    if not name:
        raise ValueError("Name darf nicht leer sein.")
    material_type = choose_from_list("Materialtyp", types, True)
    if not material_type:
        raise ValueError("Materialtyp darf nicht leer sein.")
    nozzle_diameter = input("Düsendurchmesser (mm) [0.4] (0.2/0.4/0.6): ").strip() or "0.4"
    if nozzle_diameter not in ("0.2", "0.4", "0.6"):
        raise ValueError("Düsendurchmesser muss 0.2, 0.4 oder 0.6 sein.")
    same_type = [e for e in valid if entry_type(e).casefold() == material_type.casefold()]
    generics = [e for e in same_type if str(e["base"].get("brand", "")).casefold() == "generic"]
    def supports_nozzle(entry):
        values = entry.get("nozzleDiameter", [])
        if isinstance(values, str): values = [values]
        try: return any(float(str(value).replace(",", ".")) == float(nozzle_diameter) for value in values)
        except (TypeError, ValueError): return False
    template = next((e for e in generics if supports_nozzle(e)), generics[0] if generics else same_type[0] if same_type else None)
    if template is None:
        # Script-interner Standarddatensatz für leere Datenbanken bzw. unbekannte Typen.
        template = {
            "engineVersion": "3.0.0", "printerIntName": "F012", "nozzleDiameter": ["0.4"],
            "base": {"id": "00000", "brand": "Generic", "name": "Generic", "alias": "",
                     "meterialType": material_type, "colors": ["#ffffff"], "density": 1.24,
                     "diameter": "1.75", "costPerMeter": 0, "weightPerMeter": 0, "rank": 9100,
                     "minTemp": 190, "maxTemp": 240, "isSoluble": False, "isSupport": False,
                     "shrinkageRate": 0, "softeningTemp": 0, "dryingTemp": 55, "dryingTime": 8,
                     "dryingTempLow": 50, "dryingTempHigh": 70, "mixColorInfoList": None},
            "kvParam": {"filament_vendor": "Generic", "filament_type": material_type,
                        "nozzle_temperature": "200", "nozzle_temperature_initial_layer": "200",
                        "nozzle_temperature_range_low": "190", "nozzle_temperature_range_high": "240",
                        "hot_plate_temp": "50", "hot_plate_temp_initial_layer": "50",
                        "cool_plate_temp": "0", "cool_plate_temp_initial_layer": "0",
                        "eng_plate_temp": "50", "eng_plate_temp_initial_layer": "55",
                        "textured_plate_temp": "50", "textured_plate_temp_initial_layer": "50",
                        "customized_plate_temp": "0", "customized_plate_temp_initial_layer": "0",
                        "pressure_advance": "0.04", "enable_pressure_advance": "0",
                        "filament_flow_ratio": "1", "filament_max_volumetric_speed": "12",
                        "default_filament_colour": "#ffffff"}
        }
    new_entry = json.loads(json.dumps(template))
    base = new_entry["base"]
    kv = new_entry["kvParam"]
    # Do not rewrite printer-specific compatibility or inheritance strings.
    new_entry["nozzleDiameter"] = [nozzle_diameter]
    ids = []
    for e in valid:
        try:
            ids.append(int(str(e["base"].get("id", ""))))
        except (TypeError, ValueError):
            pass
    width = max([len(str(e["base"].get("id", ""))) for e in valid] or [5])
    new_id = str(max(ids or [0]) + 1).zfill(width)
    base["id"] = new_id
    base["brand"] = brand
    base["name"] = name
    base["meterialType"] = material_type
    base["colors"] = prompt_colors(["#ffffff"])

    defaults = {}
    temperature_defaults = temperature_values(new_entry)
    temperatures = prompt_temperatures(temperature_defaults)
    for key, value in temperatures.items():
        kv[key] = str(value)
    base["minTemp"] = int(temperatures["nozzle_temperature_range_low"])
    base["maxTemp"] = int(temperatures["nozzle_temperature_range_high"])
    plate_keys = ["hot_plate_temp", "hot_plate_temp_initial_layer", "cool_plate_temp", "cool_plate_temp_initial_layer",
                  "eng_plate_temp", "eng_plate_temp_initial_layer", "textured_plate_temp", "textured_plate_temp_initial_layer",
                  "customized_plate_temp", "customized_plate_temp_initial_layer"]
    for key in plate_keys:
        defaults[key] = prompt_number(key, kv.get(key, 0), 0, 200, True)
    defaults["dryingTemp"] = prompt_number("Trocknungstemperatur", base.get("dryingTemp", 0), 0, 200, True)
    defaults["dryingTime"] = prompt_number("Trocknungszeit (Stunden)", base.get("dryingTime", 0), 0, 1000, True)
    defaults["pressure_advance"] = prompt_number("PA", kv.get("pressure_advance", 0), 0, 1.0)
    defaults["filament_flow_ratio"] = prompt_number("Flow", kv.get("filament_flow_ratio", 1), 0.5, 1.5)
    defaults["filament_max_volumetric_speed"] = prompt_number("Max. Volumengeschwindigkeit", kv.get("filament_max_volumetric_speed", 12), 0, 1000)

    base["dryingTemp"] = defaults.pop("dryingTemp")
    base["dryingTime"] = defaults.pop("dryingTime")
    for key, value in defaults.items():
        kv[key] = format(value, ".12g")
    kv["enable_pressure_advance"] = "1"
    kv["filament_vendor"] = brand
    kv["filament_type"] = material_type
    kv["default_filament_colour"] = base["colors"][0]

    if "userMaterial" in template:
        old_path = str(template["userMaterial"])
        used = set()
        for e in valid:
            path = e.get("userMaterial")
            if path:
                used.add(str(path).rstrip("/").split("/")[-1])
        width_suffix = max([len(x) for x in used if re.match(r"^[0-9a-fA-F]+$", x)] or [24])
        suffixes = [int(x, 16) for x in used if re.match(r"^[0-9a-fA-F]+$", x)]
        suffix = format(max(suffixes or [0]) + 1, "0{}x".format(width_suffix))
        new_entry["userMaterial"] = old_path.rsplit("/", 1)[0] + "/" + suffix

    if data["result"].get("count") is not None:
        data["result"]["count"] = len(entries) + 1
    entries.append(new_entry)
    print("\nZusammenfassung: {} — {} / {}, ID {}, Farbe(n) {}, nozzle {} °C, Bett {} °C, PA {}, Flow {}, max. Volumenstrom {}".format(
        brand, name, material_type, new_id, ", ".join(base["colors"]), kv.get("nozzle_temperature"), kv.get("hot_plate_temp"),
        kv.get("pressure_advance"), kv.get("filament_flow_ratio"), kv.get("filament_max_volumetric_speed")))
    answer = input("Neues Filament speichern? [y/N] ").strip().lower()
    if answer not in ("y", "j", "yes", "ja"):
        entries.pop()
        if data["result"].get("count") is not None:
            data["result"]["count"] = len(entries)
        print("Abgebrochen; Datenbank unverändert.")
        return False
    save_database(db_path, raw, data)
    return True


def new_material_mode(db_path):
    while True:
        try:
            raw, data = load_database(db_path)
            create_new_material(db_path, raw, data)
            answer = input("Weiteres Filament anlegen? [y/N] ").strip().lower()
            if answer not in ("y", "j", "yes", "ja"):
                return 0
        except (ValueError, OSError) as exc:
            print("Fehler: {}".format(exc))
            answer = input("Weiteres Filament anlegen? [y/N] ").strip().lower()
            if answer not in ("y", "j", "yes", "ja"):
                return 0


def display_value(value):
    return str(value) if value is not None else "<nicht vorhanden>"


def edit_mode(db_path):
    try:
        while True:
            raw, data = load_database(db_path)
            entries = data["result"]["list"]
            term = input("Suchfilter (Name/Marke/Typ/Farbe-hex; Enter = alle, q = zurück): ").strip()
            if term.lower() == "q":
                return 0
            lowered = term.lower()
            filtered = []
            for index, entry in enumerate(entries):
                if not isinstance(entry, dict) or not isinstance(entry.get("base"), dict) or not isinstance(entry.get("kvParam"), dict):
                    continue
                base = entry["base"]
                searchable = " ".join((str(base.get("brand", "")), str(base.get("name", "")),
                                       str(base.get("meterialType", "")), str(entry["kvParam"].get("filament_type", "")),
                                       " ".join(hex_colors(entry))))
                if not lowered or lowered in searchable.lower():
                    filtered.append((index, entry))
            filtered.sort(key=lambda item: (str(item[1]["base"].get("brand", "")).lower(),
                                            str(item[1]["base"].get("name", "")).lower(),
                                            ",".join(hex_colors(item[1])).lower()))
            if not filtered:
                print("Keine Filamente für diesen Suchfilter gefunden.")
                continue
            print("\nNr. | Marke | Name | Typ | Farbe(n) | PA | Flow | Min/1L/Norm/Max °C")
            print("-" * 120)
            for number, (_index, entry) in enumerate(filtered, 1):
                base = entry["base"]
                kv = entry["kvParam"]
                colors = hex_colors(entry)
                color_display = ",".join(colors) if colors else "<keine>"
                if sys.stdout.isatty() and "COLORTERM" in os.environ and os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit") and colors:
                    match = re.match(r"^#([0-9a-fA-F]{6})$", colors[0])
                    if match:
                        rgb = match.group(1)
                        color_display = "\033[38;2;{};{};{}m■\033[0m {}".format(int(rgb[0:2], 16), int(rgb[2:4], 16), int(rgb[4:6], 16), color_display)
                print("{} | {} | {} | {} | {} | {} | {} | {}".format(
                    number, base.get("brand", ""), base.get("name", ""),
                    base.get("meterialType", entry["kvParam"].get("filament_type", "")), color_display,
                    display_value(kv.get("pressure_advance")), display_value(kv.get("filament_flow_ratio")),
                    "/".join(display_value(temperature_values(entry).get(k)) for k in TEMPERATURE_FIELDS)))
            choice = input("Nummer wählen (q = zurück): ").strip()
            if choice.lower() == "q":
                return 0
            try:
                number = int(choice)
                if number < 1 or number > len(filtered):
                    raise ValueError()
            except ValueError:
                print("Ungültige Nummer.")
                continue
            _index, entry = filtered[number - 1]
            old_pa = entry["kvParam"].get("pressure_advance")
            old_flow = entry["kvParam"].get("filament_flow_ratio")
            old_colors = hex_colors(entry)
            print("Ausgewählt: {} — {} ({}, Farbe: {})".format(entry["base"].get("brand", ""), entry["base"].get("name", ""),
                                                    entry["base"].get("meterialType", entry["kvParam"].get("filament_type", "")), ",".join(old_colors)))
            try:
                pa_text = input("PA [{}] (Enter = unverändert): ".format(display_value(old_pa))).strip()
                flow_text = input("Flow [{}] (Enter = unverändert): ".format(display_value(old_flow))).strip()
                colors_text = input("Farbe(n) Name (DE/EN) oder Hex [{}] (Enter = unverändert): ".format(",".join(old_colors) or "<keine>")).strip()
                old_temperatures = temperature_values(entry)
                temperature_inputs = {}
                for key in TEMPERATURE_FIELDS:
                    label = TEMPERATURE_LABELS[key]
                    text = input("{} [{} °C] (Enter = unverändert): ".format(label, display_value(old_temperatures.get(key)))).strip()
                    if text:
                        temperature_inputs[key] = text
                new_temperatures = None
                if temperature_inputs:
                    parsed_temperatures, _ = validate_temperatures(temperature_inputs, old_temperatures)
                    new_temperatures = parsed_temperatures
                pa = parse_menu_number(pa_text, "PA", 0.0, 1.0) if pa_text else None
                flow = parse_menu_number(flow_text, "Flow", 0.5, 1.5) if flow_text else None
                new_colors = None
                if colors_text:
                    new_colors = parse_colors(colors_text)
                    if not new_colors:
                        raise ValueError("Bitte mindestens eine Farbe angeben.")
                if pa is None and flow is None and new_colors is None and new_temperatures is None:
                    print("Keine Werte geändert.")
                    continue
                new_pa = format(pa, ".12g") if pa is not None else display_value(old_pa)
                new_flow = format(flow, ".12g") if flow is not None else display_value(old_flow)
                print("Vorschau: PA {} → {}; Flow {} → {}; Farbe {} → {}".format(display_value(old_pa), new_pa,
                      display_value(old_flow), new_flow, ",".join(old_colors), ",".join(new_colors if new_colors is not None else old_colors)))
                answer = input("Änderungen anwenden? [y/N] ").strip().lower()
                if answer not in ("y", "j", "yes", "ja"):
                    print("Abgebrochen; Datenbank unverändert.")
                else:
                    if new_colors is not None:
                        entry["base"]["colors"] = new_colors
                        entry["kvParam"]["default_filament_colour"] = new_colors[0]
                    save_updates(db_path, raw, data, [("$.result.list[{}]".format(_index), entry, pa, flow, new_temperatures)])
            except ValueError as exc:
                print("Fehler: {}".format(exc))
            answer = input("Weiteres Filament bearbeiten? [y/N, q = zurück] ").strip().lower()
            if answer not in ("y", "j", "yes", "ja"):
                return 0
    except (EOFError, KeyboardInterrupt):
        print("\nMenü beendet.")
        return 0


def menu_mode(db_path):
    try:
        while True:
            print("\nHauptmenü")
            print("1) Filament bearbeiten (PA/Flow/Farbe/Temperaturen)")
            print("2) Neues Filament anlegen")
            print("q) Beenden")
            choice = input("Auswahl: ").strip().lower()
            if choice == "1":
                edit_mode(db_path)
            elif choice == "2":
                new_material_mode(db_path)
            elif choice == "q":
                return 0
            else:
                print("Ungültige Auswahl.")
    except (EOFError, KeyboardInterrupt):
        print("\nMenü beendet.")
        return 0

def parse_menu_number(text, label, minimum, maximum):
    try:
        value = float(text.replace(",", "."))
    except ValueError:
        raise ValueError("Ungültiger Zahlenwert für {}.".format(label))
    if not minimum <= value <= maximum:
        raise ValueError("{} außerhalb des zulässigen Bereichs {} bis {}.".format(label, minimum, maximum))
    return value


def main():
    args = parse_args()
    if args.new_mode:
        try:
            return new_material_mode(Path(args.db))
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            print("Fehler: {}".format(exc), file=sys.stderr)
            return 2
    if args.menu:
        try:
            return menu_mode(Path(args.db))
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            print("Fehler: {}".format(exc), file=sys.stderr)
            return 2
    try:
        if args.from_log:
            pa_match, flow_match = extract_log_values(args.from_log)
            pa, flow = pa_match[1], flow_match[1]
            print("Log-Vorschlag (jeweils letzter gefundener Wert):")
            print("  PA   = {}  [{}]".format(pa, pa_match[2]))
            print("  Flow = {}  [{}]".format(flow, flow_match[2]))
            validate_values(pa, flow)
            if not args.yes and not args.dry_run:
                answer = input("Diese Werte anwenden? [y/N] ").strip().casefold()
                if answer not in ("y", "j", "yes", "ja"):
                    print("Abgebrochen; Datenbank unverändert.")
                    return 0
        else:
            pa, flow = args.pa, args.flow
            validate_values(pa, flow)

        db_path = Path(args.db)
        raw, data = load_database(db_path)
        entries = list(walk_entries(data))
        if args.name is not None:
            wanted = args.name.casefold()
            found = [(path, entry) for path, entry in entries
                     if str(entry["base"].get("name", "")).casefold() == wanted]
        else:
            wanted = str(args.material_id).casefold()
            found = [(path, entry) for path, entry in entries
                     if wanted in {value.casefold() for value in id_values(entry)}]
        if not found:
            label = "Name {!r}".format(args.name) if args.name is not None else "ID {!r}".format(args.material_id)
            raise ValueError("Kein passender Datenbankeintrag für {} gefunden.".format(label))
        if len(found) > 1:
            print("Mehrere passende Einträge gefunden:")
            for path, entry in found:
                print("  {} — {} (ID: {})".format(path, entry["base"].get("name", "<ohne Name>"),
                                                    ", ".join(sorted(id_values(entry)) or ["nicht vorhanden"])))
            if not args.all:
                raise ValueError("Es wurde nichts geändert. Für alle Treffer --all angeben.")
        selected = found if args.all else found[:1]
        changes = [(path, entry, pa, flow) for path, entry in selected]
        save_updates(db_path, raw, data, changes, args.dry_run)
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print("Fehler: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
