"""Gemeinsame, GUI-unabhängige Hilfsfunktionen für Creality-Filamentdatenbanken."""
import copy
import re

COLOR_NAMES = {
    "rot": "#ff0000", "red": "#ff0000", "gruen": "#008000", "grün": "#008000", "green": "#008000",
    "blau": "#0000ff", "blue": "#0000ff", "gelb": "#ffff00", "yellow": "#ffff00",
    "schwarz": "#000000", "black": "#000000", "weiss": "#ffffff", "weiß": "#ffffff", "white": "#ffffff",
    "orange": "#ff8000", "lila": "#800080", "purple": "#800080", "violett": "#800080",
    "pink": "#ff69b4", "rosa": "#ff69b4", "grau": "#808080", "gray": "#808080", "grey": "#808080",
    "braun": "#8b4513", "brown": "#8b4513", "tuerkis": "#40e0d0", "türkis": "#40e0d0",
    "turquoise": "#40e0d0", "teal": "#008080", "cyan": "#00ffff", "magenta": "#ff00ff",
    "gold": "#ffd700", "golden": "#ffd700", "silber": "#c0c0c0", "silver": "#c0c0c0",
    "transparent": "#ffffff00", "klar": "#ffffff00", "navy": "#000080", "marineblau": "#000080",
    "beige": "#f5f5dc", "creme": "#fffdd0", "mint": "#98ff98", "mintgruen": "#98ff98", "mintgrün": "#98ff98",
    "oliv": "#808000", "olive": "#808000", "kupfer": "#b87333", "copper": "#b87333",
}
COLOR_CHOICES = tuple(sorted(COLOR_NAMES))
_HEX = re.compile(r"^#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?$")


def normalize_color(value):
    value = str(value).strip()
    if value.casefold() in COLOR_NAMES:
        return COLOR_NAMES[value.casefold()]
    if _HEX.fullmatch(value):
        return value.lower()
    raise ValueError("Unbekannte Farbe {!r}; Farbname oder #RRGGBB verwenden.".format(value))


TEMPERATURE_FIELDS = ("nozzle_temperature_range_low", "nozzle_temperature_initial_layer", "nozzle_temperature", "nozzle_temperature_range_high")
TEMPERATURE_LABELS = {
    "nozzle_temperature_range_low": "Anfangs-/Min-Temperatur",
    "nozzle_temperature_initial_layer": "First-Layer-Temperatur",
    "nozzle_temperature": "Normal-Print-Temperatur",
    "nozzle_temperature_range_high": "Maximal-Temperatur",
}


def validate_temperatures(values, current=None, require_all=False):
    """Prüft Düsentemperaturen; liefert kanonische Integer-Strings für kvParam."""
    effective = dict(current or {})
    parsed = {}
    for key in TEMPERATURE_FIELDS:
        value = values.get(key) if key in values else effective.get(key)
        if value in (None, ""):
            continue
        label = TEMPERATURE_LABELS[key]
        text = str(value).strip()
        if not re.fullmatch(r"\d+", text):
            raise ValueError("{} muss als ganze Zahl in °C angegeben werden.".format(label))
        number = int(text)
        if not 150 <= number <= 450:
            raise ValueError("{} muss zwischen 150 und 450 °C liegen.".format(label))
        parsed[key] = str(number)
    merged = dict(effective)
    merged.update(parsed)
    if require_all:
        missing = [TEMPERATURE_LABELS[k] for k in TEMPERATURE_FIELDS if merged.get(k) in (None, "")]
        if missing:
            raise ValueError("Bitte folgende Temperaturwerte angeben: {}.".format(", ".join(missing)))
    low_value = merged.get("nozzle_temperature_range_low")
    first_value = merged.get("nozzle_temperature_initial_layer")
    normal_value = merged.get("nozzle_temperature")
    high_value = merged.get("nozzle_temperature_range_high")
    low = int(low_value) if low_value not in (None, "") else None
    first = int(first_value) if first_value not in (None, "") else None
    normal = int(normal_value) if normal_value not in (None, "") else None
    high = int(high_value) if high_value not in (None, "") else None
    if low is not None and normal is not None and low > normal:
        raise ValueError("Die Anfangs-/Min-Temperatur darf nicht über der Normal-Print-Temperatur liegen.")
    if normal is not None and high is not None and normal > high:
        raise ValueError("Die Normal-Print-Temperatur darf nicht über der Maximal-Temperatur liegen.")
    if low is not None and high is not None and low > high:
        raise ValueError("Die Anfangs-/Min-Temperatur darf nicht über der Maximal-Temperatur liegen.")
    if first is not None and low is not None and high is not None and not low <= first <= high:
        raise ValueError("Die First-Layer-Temperatur muss innerhalb der Anfangs-/Min- und Maximal-Temperatur liegen.")
    return parsed, []


def temperature_values(entry):
    kv = entry.get("kvParam", {})
    base = entry.get("base", {})
    low = kv.get("nozzle_temperature_range_low")
    high = kv.get("nozzle_temperature_range_high")
    return {
        "nozzle_temperature_range_low": low if low not in (None, "") else base.get("minTemp"),
        "nozzle_temperature_initial_layer": kv.get("nozzle_temperature_initial_layer"),
        "nozzle_temperature": kv.get("nozzle_temperature"),
        "nozzle_temperature_range_high": high if high not in (None, "") else base.get("maxTemp"),
    }

def rename_material(entry, brand=None, name=None, kind=None):
    """Ändert lokal Marke/Name/Typ eines Eintrags und lässt alle anderen Felder unangetastet."""
    if not isinstance(entry, dict) or not isinstance(entry.get("base"), dict):
        raise ValueError("Filamenteintrag ist unvollständig.")
    values = {}
    for key, value in (("brand", brand), ("name", name), ("kind", kind)):
        if value is not None:
            value = str(value).strip()
            if key in ("brand", "name") and not value:
                raise ValueError("Marke und Name dürfen nicht leer sein.")
            values[key] = value
    if "brand" in values:
        entry["base"]["brand"] = values["brand"]
    if "name" in values:
        entry["base"]["name"] = values["name"]
    if "kind" in values:
        entry["base"]["meterialType"] = values["kind"]
        kv = entry.get("kvParam")
        if isinstance(kv, dict) and "filament_type" in kv:
            kv["filament_type"] = values["kind"]
    return entry


def rename_all(entries, field, old_value, new_value):
    """Ersetzt Marke oder Materialtyp exakt in allen Einträgen; Rückgabe ist die Trefferzahl."""
    if field not in ("brand", "kind"):
        raise ValueError("Massenumbenennung ist nur für Marke oder Typ verfügbar.")
    old_value = str(old_value)
    new_value = str(new_value).strip()
    if not new_value:
        raise ValueError("Der neue Name darf nicht leer sein.")
    count = 0
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("base"), dict):
            continue
        current = entry["base"].get("brand", "") if field == "brand" else material_type(entry)
        if str(current) != old_value:
            continue
        rename_material(entry, **({"brand": new_value} if field == "brand" else {"kind": new_value}))
        count += 1
    return count


def validate_database(data):
    if not isinstance(data, dict) or not isinstance(data.get("result"), dict) or not isinstance(data["result"].get("list"), list):
        raise ValueError("Datenbankstruktur ungültig: result.list fehlt oder ist keine Liste.")
    entries = data["result"]["list"]
    count = data["result"].get("count")
    if count is not None and count != len(entries):
        raise ValueError("result.count stimmt nicht mit result.list überein.")
    return entries


def material_type(entry):
    return str(entry.get("base", {}).get("meterialType") or entry.get("kvParam", {}).get("filament_type", "")).strip()


NOZZLE_DIAMETERS = ("0.2", "0.4", "0.6")


def nozzle_diameters(entry):
    """Return canonical supported nozzle sizes present in a material entry."""
    raw = entry.get("nozzleDiameter", []) if isinstance(entry, dict) else []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    result = []
    for value in raw:
        try:
            number = float(str(value).strip().replace(",", "."))
        except (TypeError, ValueError):
            continue
        canonical = next((size for size in NOZZLE_DIAMETERS if number == float(size)), None)
        if canonical and canonical not in result:
            result.append(canonical)
    return sorted(result, key=float)


def suggest_template(entries, kind, nozzle="0.4"):
    same = [e for e in entries if isinstance(e, dict) and material_type(e).casefold() == kind.casefold() and isinstance(e.get("base"), dict) and isinstance(e.get("kvParam"), dict)]
    generics = [e for e in same if str(e["base"].get("brand", "")).casefold() == "generic"]
    return next((e for e in generics if nozzle in nozzle_diameters(e)), generics[0] if generics else same[0] if same else None)


def duplicate_material(data, source_index, name=None):
    """Erzeugt eine unveröffentlichte Kopie eines Eintrags mit neuer ID und eindeutigem Namen.

    Der Aufrufer fügt die Kopie erst nach erfolgreichem Abschluss des Bearbeitungsdialogs
    in die Datenbank ein, sodass ein Abbruch keine Änderung hinterlässt.
    """
    entries = validate_database(data)
    if not isinstance(source_index, int) or isinstance(source_index, bool) or not 0 <= source_index < len(entries):
        raise IndexError("Der ausgewählte Filamenteintrag ist nicht mehr vorhanden.")
    source = entries[source_index]
    if not isinstance(source, dict) or not isinstance(source.get("base"), dict):
        raise ValueError("Filamenteintrag ist unvollständig.")
    clone = copy.deepcopy(source)
    used_ids = set()
    numeric_ids = []
    for item in entries:
        value = str(item.get("base", {}).get("id", "")) if isinstance(item, dict) else ""
        used_ids.add(value)
        try: numeric_ids.append(int(value))
        except (TypeError, ValueError): pass
    old_id = str(source["base"].get("id", ""))
    width = max([len(x) for x in used_ids] or [5])
    candidate_id = max(numeric_ids or [0]) + 1
    new_id = str(candidate_id).zfill(width)
    while new_id in used_ids:
        candidate_id += 1; new_id = str(candidate_id).zfill(width)
    clone["base"]["id"] = new_id

    names = {str(e.get("base", {}).get("name", "")).casefold() for e in entries if isinstance(e, dict)}
    base_name = str(name if name is not None else source["base"].get("name", "Filament")).strip()
    if not base_name:
        base_name = "Filament"
    if name is None:
        base_name += " (Kopie)"
    unique = base_name
    suffix = 2
    while unique.casefold() in names:
        unique = "{} ({})".format(base_name, suffix)
        suffix += 1
    clone["base"]["name"] = unique
    # Keep the existing slicer/custom-material namespace, but allocate a fresh terminal ID.
    old_path = source.get("userMaterial")
    if old_path:
        used_paths = {str(e.get("userMaterial", "")) for e in entries if isinstance(e, dict)}
        prefix = str(old_path).rsplit("/", 1)[0] + "/" if "/" in str(old_path) else ""
        suffixes = [int(v.rsplit("/", 1)[-1], 16) for v in used_paths if re.fullmatch(r"[0-9a-fA-F]+", v.rsplit("/", 1)[-1])]
        width_hex = max([len(v.rsplit("/", 1)[-1]) for v in used_paths if re.fullmatch(r"[0-9a-fA-F]+", v.rsplit("/", 1)[-1])] or [24])
        next_hex = max(suffixes or [0]) + 1
        new_path = prefix + format(next_hex, "0{}x".format(width_hex))
        while new_path in used_paths:
            next_hex += 1; new_path = prefix + format(next_hex, "0{}x".format(width_hex))
        clone["userMaterial"] = new_path
    # Never carry over a mirrored remaining-stock note to a new filament.
    notes = clone.get("kvParam", {}).get("filament_notes") if isinstance(clone.get("kvParam"), dict) else None
    if isinstance(notes, str) and notes.strip().lower().startswith("restmenge:"):
        clone["kvParam"].pop("filament_notes", None)
    elif isinstance(notes, list) and any(str(n).strip().lower().startswith("restmenge:") for n in notes):
        clone["kvParam"].pop("filament_notes", None)
    return clone


def create_material(data, brand, name, kind, colors, fields, nozzle="0.4"):
    entries = validate_database(data)
    if not str(brand).strip() or not str(name).strip() or not str(kind).strip():
        raise ValueError("Marke, Name und Materialtyp dürfen nicht leer sein.")
    nozzle = str(nozzle).strip()
    if nozzle not in NOZZLE_DIAMETERS:
        raise ValueError("Düsendurchmesser muss 0.2, 0.4 oder 0.6 sein.")
    template = suggest_template(entries, kind, nozzle)
    if template is None:
        raise ValueError("Keine Generic-/Typvorlage für {} gefunden.".format(kind))
    entry = copy.deepcopy(template)
    base, kv = entry["base"], entry["kvParam"]
    # Explicit nozzle choice updates only the schema field; printer compatibility/inheritance strings are preserved.
    entry["nozzleDiameter"] = [nozzle]
    ids = []
    for item in entries:
        try: ids.append(int(str(item.get("base", {}).get("id", ""))))
        except (AttributeError, TypeError, ValueError): pass
    width = max([len(str(item.get("base", {}).get("id", ""))) for item in entries if isinstance(item, dict)] or [5])
    base["id"] = str(max(ids or [0]) + 1).zfill(width)
    base["brand"], base["name"], base["meterialType"] = str(brand).strip(), str(name).strip(), str(kind).strip()
    normalized_colors = [normalize_color(c) for c in colors] or ["#ffffff"]
    base["colors"] = normalized_colors
    kv["filament_vendor"], kv["filament_type"] = base["brand"], base["meterialType"]
    kv["default_filament_colour"] = normalized_colors[0]
    mapping = {
        "pa": (kv, "pressure_advance"), "flow": (kv, "filament_flow_ratio"),
        "bed_temperature": (kv, "hot_plate_temp"), "bed_temperature_initial_layer": (kv, "hot_plate_temp_initial_layer"),
        "dryingTemp": (base, "dryingTemp"), "dryingTime": (base, "dryingTime"), "minTemp": (base, "minTemp"), "maxTemp": (base, "maxTemp"),
    }
    temperatures, _warnings = validate_temperatures(fields, temperature_values(entry), require_all=True)
    temperature_defaults = temperature_values(entry)
    for field in TEMPERATURE_FIELDS:
        value = temperatures.get(field, temperature_defaults.get(field))
        if value in (None, ""):
            raise ValueError("Für {} fehlt ein Generic-Vorschlagswert; bitte einen Wert setzen.".format(TEMPERATURE_LABELS[field]))
        kv[field] = str(value)
    base["minTemp"] = int(kv["nozzle_temperature_range_low"])
    base["maxTemp"] = int(kv["nozzle_temperature_range_high"])
    for field, (obj, key) in mapping.items():
        if field in TEMPERATURE_FIELDS or field in ("minTemp", "maxTemp"):
            continue
        if field in fields and fields[field] not in (None, ""):
            value = float(str(fields[field]).replace(",", "."))
            obj[key] = format(value, ".12g") if obj is kv else int(value)
    kv["enable_pressure_advance"] = "1"
    if "userMaterial" in template:
        old_path = str(template["userMaterial"])
        used = {str(e.get("userMaterial", "")).rstrip("/").split("/")[-1] for e in entries if isinstance(e, dict) and e.get("userMaterial")}
        suffixes = [int(s, 16) for s in used if re.fullmatch(r"[0-9a-fA-F]+", s)]
        width_hex = max([len(s) for s in used if re.fullmatch(r"[0-9a-fA-F]+", s)] or [24])
        entry["userMaterial"] = old_path.rsplit("/", 1)[0] + "/" + format(max(suffixes or [0]) + 1, "0{}x".format(width_hex))
    bounds = {"pa": (0, 1), "flow": (0.5, 1.5), "nozzle_temperature": (0, 500),
              "nozzle_temperature_initial_layer": (0, 500), "nozzle_temperature_range_low": (0, 500),
              "nozzle_temperature_range_high": (0, 500), "minTemp": (0, 500), "maxTemp": (0, 500),
              "bed_temperature": (0, 200), "bed_temperature_initial_layer": (0, 200),
              "dryingTemp": (0, 200), "dryingTime": (0, 1000)}
    for field, value in fields.items():
        if field in bounds and value not in (None, ""):
            numeric = float(str(value).replace(",", "."))
            low, high = bounds[field]
            if not low <= numeric <= high:
                raise ValueError("{} muss zwischen {} und {} liegen.".format(field, low, high))
    entries.append(entry)
    if data["result"].get("count") is not None: data["result"]["count"] = len(entries)
    return entry


# Filament stock helpers (independent of GUI and network).
import math
import json

STOCK_DEFAULT_DENSITY = 1.24

def mm_to_gram(length_mm, density=STOCK_DEFAULT_DENSITY):
    """Convert 1.75 mm filament length (mm) to mass (g), using density g/cm³."""
    length = float(length_mm); rho = float(density)
    if not math.isfinite(length) or length < 0:
        raise ValueError("Filamentlänge muss endlich und nicht negativ sein.")
    if not math.isfinite(rho) or rho <= 0:
        raise ValueError("Dichte muss eine positive endliche Zahl sein.")
    return math.pi * (1.75 / 2.0) ** 2 * length * rho / 1000.0

def validate_stock(data):
    """Validate and normalize stock JSON; returns a fresh canonical dict."""
    if not isinstance(data, dict) or set(("active", "spools")) - set(data):
        raise ValueError("Bestandsstruktur muss active und spools enthalten.")
    if data["active"] is not None and not isinstance(data["active"], str):
        raise ValueError("active muss ein Filamentname oder null sein.")
    if not isinstance(data["spools"], dict):
        raise ValueError("spools muss ein Objekt sein.")
    result = {"active": data["active"], "spools": {}, "consumption_log": []}
    raw_log = data.get("consumption_log", [])
    if not isinstance(raw_log, list):
        raise ValueError("consumption_log muss eine Liste sein.")
    for record in raw_log:
        if not isinstance(record, dict):
            raise ValueError("Ungültiger Eintrag im Verbrauchslog.")
        name = record.get("spool")
        try:
            grams = float(record.get("grams", 0))
            applied = float(record.get("applied_g", grams))
        except (TypeError, ValueError):
            raise ValueError("Verbrauchslog enthält ungültige Grammwerte.")
        if not isinstance(name, str) or not name.strip() or not math.isfinite(grams) or grams < 0 or not math.isfinite(applied) or applied < 0:
            raise ValueError("Verbrauchslog enthält ungültige Daten.")
        result["consumption_log"].append({"spool": name, "grams": grams, "applied_g": applied,
                                           "date": str(record.get("date", "")),
                                           "note": str(record.get("note", "")),
                                           "source": str(record.get("source", "manual"))})
    for name, spool in data["spools"].items():
        if not isinstance(name, str) or not name.strip() or not isinstance(spool, dict):
            raise ValueError("Ungültiger Spulenname oder Spuleneintrag.")
        values = {}
        for field, default in (("total_g", 1000), ("remaining_g", 1000), ("density", STOCK_DEFAULT_DENSITY), ("warn_g", 100)):
            try: number = float(spool.get(field, default))
            except (TypeError, ValueError): raise ValueError("{} muss numerisch sein ({})".format(field, name))
            if not math.isfinite(number) or number < 0 or (field == "density" and number <= 0):
                raise ValueError("Ungültiger Wert für {} ({})".format(field, name))
            values[field] = number
        if values["remaining_g"] > values["total_g"]:
            raise ValueError("Restmenge überschreitet Spulengewicht ({})".format(name))
        result["spools"][name] = values
    if result["active"] is not None and result["active"] not in result["spools"]:
        raise ValueError("Aktives Filament ist nicht in spools enthalten.")
    return result

def normalize_stock(data):
    return validate_stock(data)

def load_stock(source):
    """Load and validate from a JSON path or file-like object."""
    if hasattr(source, "read"):
        return validate_stock(json.load(source))
    with open(source, "r", encoding="utf-8-sig") as stream:
        return validate_stock(json.load(stream))

def stock_json_bytes(data):
    normalized = validate_stock(data)
    return (json.dumps(normalized, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

def _test_stock_helpers():
    import unittest
    class StockTests(unittest.TestCase):
        def test_mass(self):
            self.assertAlmostEqual(mm_to_gram(1000, 1.24), 2.979, places=2)
        def test_normalize_defaults_and_active(self):
            got = normalize_stock({"active": "PLA", "spools": {"PLA": {}}})
            self.assertEqual(got["spools"]["PLA"]["total_g"], 1000)
            self.assertEqual(got["spools"]["PLA"]["warn_g"], 100)
        def test_reject_overfull(self):
            with self.assertRaises(ValueError): validate_stock({"active": None, "spools": {"x": {"total_g": 1, "remaining_g": 2}}})
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(StockTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    _test_stock_helpers()


def record_consumption(data, spool_name, grams, note="", date=None, initial_weight=None, density=STOCK_DEFAULT_DENSITY):
    """Bucht Verbrauch; fehlende Spulen können optional mit Anfangsgewicht neu angelegt werden."""
    stock = validate_stock(data)
    if not isinstance(spool_name, str) or not spool_name.strip():
        raise ValueError("Filamentname darf nicht leer sein.")
    try:
        amount = float(grams)
    except (TypeError, ValueError):
        raise ValueError("Verbrauch muss eine Zahl sein.")
    if not math.isfinite(amount) or amount < 0:
        raise ValueError("Verbrauch muss endlich und nicht negativ sein.")
    created_spool = spool_name not in stock["spools"]
    if created_spool:
        if initial_weight is None:
            raise ValueError("Für dieses Filament ist keine Spule im Bestand gespeichert.")
        try:
            total = float(initial_weight)
            rho = float(density)
        except (TypeError, ValueError):
            raise ValueError("Anfangsgewicht und Dichte müssen Zahlen sein.")
        if not math.isfinite(total) or total <= 0:
            raise ValueError("Anfangsgewicht muss eine positive endliche Zahl sein.")
        if not math.isfinite(rho) or rho <= 0:
            raise ValueError("Dichte muss eine positive endliche Zahl sein.")
        stock["spools"][spool_name] = {"total_g": total, "remaining_g": total,
                                        "density": rho, "warn_g": 100.0}
    spool = stock["spools"][spool_name]
    before = spool["remaining_g"]
    applied = min(before, amount)
    spool["remaining_g"] = max(0.0, before - amount)
    stock["consumption_log"].append({"spool": spool_name, "grams": amount, "applied_g": applied,
                                     "date": date or __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
                                     "note": str(note), "source": "manual"})
    return validate_stock(stock), {"before_g": before, "after_g": spool["remaining_g"], "applied_g": applied,
                                   "created_spool": created_spool}


def undo_last_consumption(data):
    """Macht den zuletzt gespeicherten Verbrauchseintrag rückgängig; liefert (Daten, Logeintrag)."""
    stock = validate_stock(data)
    if not stock["consumption_log"]:
        raise ValueError("Es gibt keinen Verbrauchseintrag zum Rückgängigmachen.")
    record = stock["consumption_log"][-1]
    spool = stock["spools"].get(record["spool"])
    if spool is None:
        raise ValueError("Die zugehörige Spule fehlt; Rückgängig nicht möglich.")
    spool["remaining_g"] = min(spool["total_g"], spool["remaining_g"] + record["applied_g"])
    stock["consumption_log"].pop()
    return validate_stock(stock), record


def meter_to_gram(length_m, density=STOCK_DEFAULT_DENSITY, diameter_mm=1.75):
    """Convert filament length in meters to mass in grams for the supplied density/diameter."""
    length = float(length_m); rho = float(density); diameter = float(diameter_mm)
    if not math.isfinite(length) or length < 0:
        raise ValueError("Filamentlänge muss endlich und nicht negativ sein.")
    if not math.isfinite(rho) or rho <= 0 or not math.isfinite(diameter) or diameter <= 0:
        raise ValueError("Dichte und Filamentdurchmesser müssen positiv und endlich sein.")
    return math.pi * (diameter / 2.0) ** 2 * (length * 1000.0) * rho / 1000.0
