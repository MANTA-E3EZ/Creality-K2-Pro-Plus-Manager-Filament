"""Gemeinsame Material- und Farbkonstanten für beide Druckermodi (stdlib)."""
# Prefer the canonical implementation, but keep this module usable if the core
# module is unavailable during a partial import or standalone utility use.
try:
    from filament_core import normalize_color
except ImportError:
    import re

    _FALLBACK_COLORS = {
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
    _HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}(?:[0-9a-fA-F]{2})?$")

    def normalize_color(value):
        value = str(value).strip()
        if value.casefold() in _FALLBACK_COLORS:
            return _FALLBACK_COLORS[value.casefold()]
        if _HEX_COLOR.fullmatch(value):
            return value.lower()
        raise ValueError("Unbekannte Farbe {!r}; Farbname oder #RRGGBB verwenden.".format(value))

MATERIALS = ("PLA", "PETG", "ABS", "ASA", "TPU", "PA", "PC")
VENDORS = ("Eryone", "Creality", "Generic", "Polymaker", "eSUN", "SUNLU", "Prusament")
TYPE_DEFAULTS = {
    "PLA":  {"nozzle": 220, "bed": 50, "pa": 0.05, "flow": 0.945, "density": 1.24},
    "PETG": {"nozzle": 240, "bed": 70, "pa": 0.076, "flow": 0.945, "density": 1.27},
    "ABS":  {"nozzle": 250, "bed": 100, "pa": 0.05, "flow": 0.94, "density": 1.04},
    "ASA":  {"nozzle": 250, "bed": 90, "pa": 0.06, "flow": 0.94, "density": 1.07},
    "TPU":  {"nozzle": 230, "bed": 50, "pa": 0.06, "flow": 0.95, "density": 1.21},
    "PA":   {"nozzle": 270, "bed": 90, "pa": 0.08, "flow": 0.94, "density": 1.14},
    "PC":   {"nozzle": 270, "bed": 100, "pa": 0.06, "flow": 0.94, "density": 1.20},
}
