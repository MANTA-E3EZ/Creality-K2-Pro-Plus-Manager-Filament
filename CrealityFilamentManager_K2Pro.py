#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Creality K2 Pro Filament Manager – reine Python-Standardbibliothek."""
import json
import os
import re
import shutil
import sys
import time
import tempfile
import math
import zipfile
from filament_shared import MATERIALS, TYPE_DEFAULTS, VENDORS, normalize_color
from pathlib import Path

PROFILE_DIR = 'filament/'
FIELD_KEYS = {
    'nozzle': 'nozzle_temperature', 'bed': 'hot_plate_temp',
    'pa': 'pressure_advance', 'flow': 'filament_flow_ratio',
    'density': 'filament_density',
}


def first(value, default=''):
    if isinstance(value, (list, tuple)):
        return value[0] if value else default
    return value if value is not None else default


def set_value(profile, key, value):
    """Set a slicer array-valued setting, preserving its convention."""
    old = profile.get(key)
    text = str(value)
    profile[key] = [text] if isinstance(old, (list, tuple)) or old is None else text


def classify(profile, filename=''):
    explicit = str(first(profile.get('filament_type'), '')).strip()
    haystack = ' '.join((explicit, str(first(profile.get('name'), '')), filename,
                         str(first(profile.get('inherits'), '')))).upper()
    if explicit:
        return explicit
    # Prefer longer tokens first to keep PC-ABS from being classified as PC.
    for material in ('PCTG', 'PETG-CF', 'PC-ABS', 'TPU', 'ASA', 'ABS', 'PETG', 'PLA', 'PA', 'PC'):
        if re.search(r'(?<![A-Z0-9])' + re.escape(material) + r'(?![A-Z0-9])', haystack):
            return material
    return 'Unbekannt'


def vendor_of(profile):
    return str(first(profile.get('filament_vendor'), '')).strip()


def display_name(profile, filename=''):
    return str(first(profile.get('name'), Path(filename).stem)).strip()


def profile_list(entries):
    result = []
    for name in entries:
        if name.startswith(PROFILE_DIR) and name.lower().endswith('.json'):
            try:
                data = json.loads(entries[name].decode('utf-8-sig'))
                if isinstance(data, dict):
                    result.append({'member': name, 'data': data})
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
    return result


def load_bundle(path):
    """Return archive members as bytes and structured filament profile records."""
    with zipfile.ZipFile(path, 'r') as archive:
        if archive.testzip():
            raise ValueError('ZIP-Prüfsumme fehlgeschlagen; Archiv ist beschädigt.')
        entries = {info.filename: archive.read(info.filename) for info in archive.infolist()}
        comment = archive.comment
        infos = {info.filename: info for info in archive.infolist()}
    profiles = profile_list(entries)
    if not profiles:
        raise ValueError('Keine lesbaren filament/*.json-Profile im Archiv gefunden.')
    return {'entries': entries, 'profiles': profiles, 'comment': comment, 'infos': infos,
            'path': str(path)}


def choose_template(profiles, material):
    """Choose an existing same-material base, then a Generic profile, then any sample."""
    candidates = [p for p in profiles if classify(p['data'], p['member']) == material]
    generic = [p for p in candidates if 'generic' in display_name(p['data'], p['member']).lower()]
    if generic:
        return generic[0]
    if candidates:
        return candidates[0]
    all_generic = [p for p in profiles if 'generic' in display_name(p['data'], p['member']).lower()]
    return all_generic[0] if all_generic else (profiles[0] if profiles else None)


def suggested_values(profiles, material):
    """Suggestions are taken from an existing material/Generic profile where possible."""
    defaults = TYPE_DEFAULTS.get(material, TYPE_DEFAULTS['PLA']).copy()
    template = choose_template(profiles, material)
    if template:
        d = template['data']
        for field, key in FIELD_KEYS.items():
            raw = first(d.get(key), None)
            try:
                if raw not in (None, ''):
                    defaults[field] = float(raw) if field in ('pa', 'flow', 'density') else int(float(raw))
            except (ValueError, TypeError):
                pass
    # Existing profile may lack a sparse setting; keep material-specific fallback.
    return defaults, template


def make_profile(profiles, name, vendor, material, color, values):
    template = choose_template(profiles, material)
    data = dict(template['data']) if template else {}
    data = json.loads(json.dumps(data))  # deep copy using stdlib
    # Do not make (for example) a new ABS profile inherit from Generic PLA just
    # because this bundle has no generic ABS sample to copy from.
    if template and classify(template['data'], template['member']) != material:
        data.pop('inherits', None)
    data.update({'name': name, 'filament_settings_id': [name], 'from': 'User',
                 'is_custom_defined': '1', 'filament_vendor': [vendor],
                 'filament_type': [material], 'default_filament_colour': [normalize_color(color)]})
    for field, key in FIELD_KEYS.items():
        set_value(data, key, values[field])
    set_value(data, 'nozzle_temperature_initial_layer', values['nozzle'])
    set_value(data, 'hot_plate_temp_initial_layer', values['bed'])
    return data


def duplicate_profile(records, source, name=None):
    """Deep-copy one profile as a fresh, uniquely named, uncommitted record."""
    if not isinstance(source, dict) or not isinstance(source.get('data'), dict):
        raise ValueError('Filamenteintrag ist unvollständig.')
    clone = json.loads(json.dumps(source, ensure_ascii=False))
    used_members = {str(r.get('member', '')).casefold() for r in records if isinstance(r, dict)}
    used_names = {display_name(r.get('data', {}), r.get('member', '')).casefold() for r in records if isinstance(r, dict)}
    original = display_name(source['data'], source.get('member', 'Filament'))
    stem = str(name if name is not None else original + ' (Kopie)').strip() or 'Filament (Kopie)'
    candidate, n = stem, 2
    while candidate.casefold() in used_names or (PROFILE_DIR + candidate + '.json').casefold() in used_members:
        candidate = f'{stem} ({n})'; n += 1
    clone['data']['name'] = candidate
    clone['data']['filament_settings_id'] = [candidate]
    member_base = re.sub(r'[\\/:*?"<>|]+', '_', candidate).strip(' .') or 'Filament'
    member = f'{PROFILE_DIR}{member_base}.json'
    # Also avoid sanitized filename collisions.
    n = 2
    while member.casefold() in used_members:
        member = f'{PROFILE_DIR}{member_base} ({n}).json'; n += 1
    clone['member'] = member
    return clone


def save_bundle(bundle, destination, profiles=None):
    """Write a new ZIP bundle, backup an existing destination, never alter source."""
    destination = Path(destination)
    if Path(bundle['path']).resolve() == destination.resolve():
        raise ValueError('Zieldatei muss vom Original verschieden sein.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    entries = dict(bundle['entries'])
    for record in (profiles if profiles is not None else bundle['profiles']):
        
        if not isinstance(record, dict) or not isinstance(record.get('data'), dict) or not isinstance(record.get('member'), str):
            raise ValueError('Ungültiger Filamenteintrag im Export.')
        payload = json.dumps(record['data'], ensure_ascii=False, indent=4, allow_nan=False) + '\n'
        json.loads(payload)
        entries[record['member']] = payload.encode('utf-8')
    if profiles is not None:
        try:
            structure = json.loads(entries['bundle_structure.json'].decode('utf-8'))
            structure['filament_config'] = [p['member'] for p in profiles]
            entries['bundle_structure.json'] = (json.dumps(structure, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        except (KeyError, ValueError, TypeError):
            pass
    backup = None
    if destination.exists():
        stamp = time.strftime('%Y%m%d-%H%M%S')
        backup = destination.with_name(destination.name + '.' + stamp + '.bak')
        suffix = 1
        while backup.exists():
            backup = destination.with_name(destination.name + '.' + stamp + f'.{suffix}.bak')
            suffix += 1
        shutil.copy2(destination, backup)
    temp = destination.with_name(destination.name + '.tmp')
    try:
        with zipfile.ZipFile(temp, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.comment = bundle.get('comment', b'')
            for member, payload in entries.items():
                old = bundle.get('infos', {}).get(member)
                info = zipfile.ZipInfo(member, old.date_time if old else time.localtime()[:6])
                info.compress_type = zipfile.ZIP_DEFLATED
                if old:
                    info.external_attr = old.external_attr
                    info.comment = old.comment
                archive.writestr(info, payload)
        with zipfile.ZipFile(temp) as check:
            bad = check.testzip()
            if bad:
                raise ValueError('Validierung des gespeicherten ZIP fehlgeschlagen: ' + bad)
        os.replace(temp, destination)
    finally:
        if temp.exists():
            temp.unlink()
    return str(backup) if backup else None


def spool_file_for(bundle_path):
    p = Path(bundle_path)
    return p.with_name(p.stem + '_spools.json')


def load_spools(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError):
        return []


def write_spools(path, spools):
    """Validiert Spulendaten und ersetzt die Datei atomar; vorhandenes Ziel sichern."""
    p = Path(path)
    if not isinstance(spools, list) or any(not isinstance(x, dict) for x in spools):
        raise ValueError('Spulendaten müssen eine Liste von Objekten sein.')
    payload = json.dumps(spools, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    checked = json.loads(payload)
    if not isinstance(checked, list):
        raise ValueError('JSON-Prüfung der Spulendaten fehlgeschlagen.')
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        stamp = time.strftime('%Y%m%d-%H%M%S')
        backup = p.with_name(p.name + '.' + stamp + '.bak')
        n = 1
        while backup.exists():
            backup = p.with_name(p.name + '.' + stamp + f'.{n}.bak'); n += 1
        shutil.copy2(p, backup)
    fd, tmpname = tempfile.mkstemp(prefix='.' + p.name + '.', suffix='.tmp', dir=str(p.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(payload); f.flush(); os.fsync(f.fileno())
        with open(tmpname, 'r', encoding='utf-8') as f:
            if not isinstance(json.load(f), list): raise ValueError('JSON-Prüfung vor Commit fehlgeschlagen.')
        os.replace(tmpname, p)
    finally:
        if os.path.exists(tmpname): os.unlink(tmpname)


def _self_test(path):
    bundle = load_bundle(path)
    assert len(bundle['profiles']) == 36, len(bundle['profiles'])
    before = bundle['entries']
    records = bundle['profiles']
    # Verify template suggestion, edit, append, save, archive readability and content roundtrip.
    vals, template = suggested_values(records, 'PLA')
    assert template and vals['nozzle'] > 0
    changed = json.loads(json.dumps(records))
    changed[0]['data']['pressure_advance'] = ['0.123']
    new_data = make_profile(records, 'SELFTEST FILAMENT', 'Testmaker', 'PLA', '#abcdef', vals)
    changed.append({'member':'filament/SELFTEST FILAMENT.json', 'data':new_data})
    target = Path('/home/user/k2pro-selftest.creality_printer')
    save_bundle(bundle, target, changed)
    reread = load_bundle(target)
    assert len(reread['profiles']) == len(records) + 1
    assert first(reread['profiles'][0]['data'].get('pressure_advance')) == '0.123'
    assert display_name(reread['profiles'][-1]['data']) == 'SELFTEST FILAMENT'
    # Unmodified members stay byte-identical (only changed/new files and bundle index are rewritten).
    assert before['printer/Creality K2 Pro 0.4 nozzle.json'] == reread['entries']['printer/Creality K2 Pro 0.4 nozzle.json']
    assert not Path(path).samefile(target)
    target.unlink()
    return f'OK: {len(records)} Ausgangsprofile, Profiländerung/Neuanlage, ZIP-Roundtrip und Originalschutz.'


# Tkinter is only needed for interactive GUI startup; import remains headless-testable.
def run_gui(initial_path=None, root=None):
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, simpledialog, colorchooser

    class App:
        def __init__(self, root):
            self.root = root
            self.root.title('Creality Filament Manager — K2 Pro 0.4')
            self.root.geometry('1120x700')
            self.bundle = None
            self.records = []
            self.spools = []
            self.spool_path = None
            self._build()
            if initial_path:
                self.open_bundle(initial_path)

        def _build(self):
            bar = ttk.Frame(self.root, padding=8); bar.pack(fill='x')
            ttk.Button(bar, text='Profilarchiv öffnen…', command=self.open_dialog).pack(side='left')
            ttk.Button(bar, text='Speichern unter…', command=self.save_dialog).pack(side='left', padx=5)
            self.path_label = ttk.Label(bar, text='Kein Archiv geladen'); self.path_label.pack(side='left', padx=10)
            filters = ttk.Frame(self.root, padding=(8,0,8,8)); filters.pack(fill='x')
            ttk.Label(filters, text='Hersteller:').pack(side='left')
            self.vendor_filter = tk.StringVar(value='Alle')
            self.vendor_combo = ttk.Combobox(filters, textvariable=self.vendor_filter, state='readonly', width=22)
            self.vendor_combo.pack(side='left', padx=(4,14)); self.vendor_combo.bind('<<ComboboxSelected>>', lambda e:self.refresh())
            ttk.Label(filters, text='Typ:').pack(side='left')
            self.type_filter = tk.StringVar(value='Alle')
            self.type_combo = ttk.Combobox(filters, textvariable=self.type_filter, state='readonly', width=16)
            self.type_combo.pack(side='left', padx=4); self.type_combo.bind('<<ComboboxSelected>>', lambda e:self.refresh())
            ttk.Button(filters, text='Filter zurücksetzen', command=self.reset_filters).pack(side='left', padx=10)
            ttk.Button(filters, text='Neues Filament…', command=self.new_profile).pack(side='right')
            ttk.Button(filters, text='Kopieren', command=self.duplicate_selected).pack(side='right', padx=5)
            ttk.Button(filters, text='Profil bearbeiten…', command=self.edit_profile).pack(side='right', padx=5)
            cols = ('vendor','name','type','nozzle','bed','pa','flow','density')
            self.tree = ttk.Treeview(self.root, columns=cols, show='headings', selectmode='browse')
            headings = [('vendor','Hersteller'),('name','Profilname'),('type','Typ'),('nozzle','Düse °C'),('bed','Bett °C'),('pa','PA'),('flow','Flow'),('density','Dichte g/cm³')]
            for col,label in headings:
                self.tree.heading(col,text=label); self.tree.column(col,width=110 if col!='name' else 300,anchor='w' if col in ('vendor','name') else 'center')
            self.tree.pack(fill='both',expand=True,padx=8,pady=(0,6))
            self.tree.bind('<Button-3>', self.profile_context_menu)
            bottom = ttk.LabelFrame(self.root, text='Spulenverbrauch (lokale JSON-Datei)', padding=8); bottom.pack(fill='x',padx=8,pady=(0,8))
            self.spool_tree = ttk.Treeview(bottom, columns=('spool','profile','remaining','tare','initial'), show='headings', height=5)
            for c,t,w in [('spool','Spule / Kennung',190),('profile','Filamentprofil',310),('remaining','Rest g',100),('tare','Spulengewicht g',125),('initial','Startfilament g',130)]:
                self.spool_tree.heading(c,text=t); self.spool_tree.column(c,width=w,anchor='w' if c in ('spool','profile') else 'center')
            self.spool_tree.pack(side='left',fill='x',expand=True)
            controls=ttk.Frame(bottom);controls.pack(side='right',padx=(8,0))
            ttk.Button(controls,text='Spule anlegen…',command=self.add_spool).pack(fill='x',pady=2)
            ttk.Button(controls,text='Druckverbrauch eintragen…',command=self.consume_spool).pack(fill='x',pady=2)
            self.status=ttk.Label(self.root,text='Bereit',anchor='w');self.status.pack(fill='x',padx=10,pady=(0,5))

        def open_dialog(self):
            path=filedialog.askopenfilename(title='Creality-Profilarchiv wählen',filetypes=[('Creality printer bundle','*.creality_printer'),('ZIP-Archive','*.zip'),('Alle Dateien','*.*')])
            if path:self.open_bundle(path)
        def open_bundle(self,path):
            try:
                self.bundle=load_bundle(path); self.records=self.bundle['profiles']; self.spool_path=spool_file_for(path); self.spools=load_spools(self.spool_path)
                self.path_label.config(text=Path(path).name);self.status.config(text=f'{len(self.records)} Filamentprofile geladen — Original bleibt unverändert; Export über „Speichern unter…“.')
                self.update_filter_values();self.refresh();self.refresh_spools()
            except Exception as e:messagebox.showerror('Laden fehlgeschlagen',str(e),parent=self.root)
        def update_filter_values(self):
            vendors=sorted({vendor_of(p['data']) or '(nicht angegeben)' for p in self.records},key=str.casefold)
            types=sorted({classify(p['data'],p['member']) for p in self.records},key=str.casefold)
            self.vendor_combo['values']=['Alle']+vendors;self.type_combo['values']=['Alle']+types
            if self.vendor_filter.get() not in self.vendor_combo['values']:self.vendor_filter.set('Alle')
            if self.type_filter.get() not in self.type_combo['values']:self.type_filter.set('Alle')
        def reset_filters(self):self.vendor_filter.set('Alle');self.type_filter.set('Alle');self.refresh()
        def refresh(self):
            self.tree.delete(*self.tree.get_children())
            if not self.records:return
            for i,p in enumerate(self.records):
                d=p['data'];v=vendor_of(d) or '(nicht angegeben)';typ=classify(d,p['member'])
                if self.vendor_filter.get() not in ('Alle',v) or self.type_filter.get() not in ('Alle',typ):continue
                def val(k):
                    x=first(d.get(k),'');return str(x) if x!='' else '—'
                self.tree.insert('', 'end', iid=str(i), values=(v,display_name(d,p['member']),typ,val('nozzle_temperature'),val('hot_plate_temp'),val('pressure_advance'),val('filament_flow_ratio'),val('filament_density')))
        def selected(self):
            sel=self.tree.selection()
            if not sel:messagebox.showinfo('Auswahl','Bitte zuerst ein Profil markieren.',parent=self.root);return None
            return self.records[int(sel[0])]
        def numeric_dialog(self,title,fields,initial):
            win=tk.Toplevel(self.root);win.title(title);win.transient(self.root);win.grab_set();vars={}
            frame=ttk.Frame(win,padding=12);frame.pack(fill='both',expand=True)
            for row,(key,label) in enumerate(fields):
                ttk.Label(frame,text=label).grid(row=row,column=0,sticky='w',padx=(0,12),pady=4)
                var=tk.StringVar(value=str(initial.get(key,'')));vars[key]=var
                ttk.Entry(frame,textvariable=var,width=24).grid(row=row,column=1,sticky='ew',pady=4)
            result={'values':None}
            def accept():
                try:
                    vals={k:float(v.get().strip()) for k,v in vars.items()}
                    for k in ('nozzle','bed'):
                        if k in vals:vals[k]=int(vals[k])
                    if any(x<0 for x in vals.values()):raise ValueError('Werte dürfen nicht negativ sein.')
                except ValueError as e:messagebox.showerror('Ungültige Eingabe',str(e),parent=win);return
                result['values']=vals;win.destroy()
            buttons=ttk.Frame(frame);buttons.grid(row=len(fields),column=0,columnspan=2,sticky='e',pady=(10,0))
            ttk.Button(buttons,text='Abbrechen',command=win.destroy).pack(side='right',padx=4);ttk.Button(buttons,text='Übernehmen',command=accept).pack(side='right')
            win.wait_window();return result['values']
        def profile_context_menu(self,event):
            iid=self.tree.identify_row(event.y)
            if not iid:return
            self.tree.selection_set(iid);self.tree.focus(iid)
            menu=tk.Menu(self.root,tearoff=False);menu.add_command(label='Profil kopieren…',command=self.duplicate_selected)
            menu.tk_popup(event.x_root,event.y_root)
        def duplicate_selected(self):
            source=self.selected()
            if source:self.new_profile(source=source)
        def edit_profile(self):
            p=self.selected()
            if not p:return
            d=p['data'];initial={f:first(d.get(k),TYPE_DEFAULTS['PLA'][f]) for f,k in FIELD_KEYS.items()}
            vals=self.numeric_dialog('Profil bearbeiten', [('nozzle','Düsentemperatur °C'),('bed','Bett-Temperatur °C'),('pa','Pressure advance'),('flow','Flow ratio')],initial)
            if vals:
                for f in ('nozzle','bed','pa','flow'):set_value(d,FIELD_KEYS[f],vals[f])
                set_value(d,'nozzle_temperature_initial_layer',vals['nozzle']);set_value(d,'hot_plate_temp_initial_layer',vals['bed'])
                self.refresh();self.status.config(text='Profil geändert — Änderungen werden erst beim Export gespeichert.')
        def new_profile(self,source=None):
            if not self.bundle:messagebox.showinfo('Archiv fehlt','Bitte zuerst ein Profilarchiv laden.',parent=self.root);return
            dlg=tk.Toplevel(self.root);dlg.title('Filamentprofil kopieren' if source else 'Neues Filamentprofil');dlg.transient(self.root);dlg.grab_set()
            frm=ttk.Frame(dlg,padding=12);frm.pack(fill='both',expand=True)
            fields=[('name','Profilname'),('vendor','Hersteller'),('material','Materialtyp')];vars={}
            for r,(k,label) in enumerate(fields):
                ttk.Label(frm,text=label).grid(row=r,column=0,sticky='w',padx=(0,12),pady=4)
                defaults={'vendor':'Eryone','material':'PLA'}
                if source:
                    defaults.update({'name':display_name(source['data'],source['member'])+' (Kopie)','vendor':vendor_of(source['data']) or 'Eryone','material':classify(source['data'],source['member'])})
                vars[k]=tk.StringVar(value=defaults.get(k,''))
                if k=='material':ttk.Combobox(frm,textvariable=vars[k],values=list(MATERIALS),state='readonly',width=26).grid(row=r,column=1,sticky='ew',pady=4)
                elif k=='vendor':ttk.Combobox(frm,textvariable=vars[k],values=list(VENDORS),width=26).grid(row=r,column=1,sticky='ew',pady=4)
                else:ttk.Entry(frm,textvariable=vars[k],width=28).grid(row=r,column=1,sticky='ew',pady=4)
            color={'value':str(first(source['data'].get('default_filament_colour'),'#000000')) if source else '#000000'}
            swatch=tk.Label(frm,text='       ',bg=color['value'],relief='sunken');swatch.grid(row=3,column=1,sticky='w')
            def pick():
                c=colorchooser.askcolor(color['value'],parent=dlg,title='Filamentfarbe wählen')
                if c and c[1]:color['value']=c[1];swatch.config(bg=c[1])
            ttk.Label(frm,text='Farbe').grid(row=3,column=0,sticky='w',pady=4);ttk.Button(frm,text='Farbe wählen…',command=pick).grid(row=3,column=2,padx=4)
            result={'ok':False}
            def next_step():
                name=vars['name'].get().strip();mat=vars['material'].get().strip().upper()
                if not name:messagebox.showerror('Fehler','Profilname ist erforderlich.',parent=dlg);return
                if mat not in TYPE_DEFAULTS:messagebox.showerror('Fehler','Unbekannter Materialtyp.',parent=dlg);return
                vals,template=suggested_values(self.records,mat)
                if source:
                    d=source['data']
                    for f,k in FIELD_KEYS.items():
                        raw=first(d.get(k),None)
                        try:
                            if raw not in (None,''): vals[f]=float(raw) if f in ('pa','flow','density') else int(float(raw))
                        except (ValueError,TypeError): pass
                elif template:self.status.config(text=f'Vorschlagswerte: {display_name(template["data"],template["member"])} (oder Standardwerte wo nicht vorhanden).')
                dlg.destroy()
                edits=self.numeric_dialog('Temperatur- und Materialwerte', [('nozzle','Düsentemperatur °C'),('bed','Bett-Temperatur °C'),('pa','Pressure advance'),('flow','Flow ratio'),('density','Dichte g/cm³')],vals)
                if not edits:return
                if source:
                    record=duplicate_profile(self.records,source,name)
                    d=record['data']
                    d['filament_vendor']=[vars['vendor'].get().strip()]
                    d['filament_type']=[mat]
                    d['default_filament_colour']=[normalize_color(color['value'])]
                    for f,k in FIELD_KEYS.items():set_value(d,k,edits[f])
                    set_value(d,'nozzle_temperature_initial_layer',edits['nozzle'])
                    set_value(d,'hot_plate_temp_initial_layer',edits['bed'])
                    self.records.append(record)
                else:
                    d=make_profile(self.records,name,vars['vendor'].get().strip(),mat,color['value'],edits)
                    record=duplicate_profile(self.records,{'member':f'{PROFILE_DIR}{name}.json','data':d},name)
                    # For a new profile, choose a unique path against the actual records.
                    self.records.append(record)
                self.update_filter_values();self.refresh();self.status.config(text=('Profil kopiert' if source else 'Neues Profil angelegt')+' — noch nicht exportiert.')
            btn=ttk.Frame(frm);btn.grid(row=4,column=0,columnspan=3,sticky='e',pady=(10,0));ttk.Button(btn,text='Abbrechen',command=dlg.destroy).pack(side='right',padx=4);ttk.Button(btn,text='Temperaturen festlegen…',command=next_step).pack(side='right')
            dlg.wait_window()
        def save_dialog(self):
            if not self.bundle:messagebox.showinfo('Archiv fehlt','Bitte zuerst ein Profilarchiv laden.',parent=self.root);return
            source=Path(self.bundle['path']);suggest=source.with_name(source.stem+'_bearbeitet'+source.suffix)
            path=filedialog.asksaveasfilename(title='Geändertes Profilarchiv speichern',initialdir=str(suggest.parent),initialfile=suggest.name,defaultextension='.creality_printer',filetypes=[('Creality printer bundle','*.creality_printer'),('ZIP-Archive','*.zip')])
            if not path:return
            try:
                backup=save_bundle(self.bundle,path,self.records)
                msg=f'Archiv gespeichert: {Path(path).name}\nDas Original wurde nicht verändert.'
                if backup:msg+=f'\nVorhandenes Ziel gesichert: {Path(backup).name}'
                messagebox.showinfo('Gespeichert',msg,parent=self.root);self.status.config(text=f'Exportiert: {path}')
            except Exception as e:messagebox.showerror('Speichern fehlgeschlagen',str(e),parent=self.root)
        def refresh_spools(self):
            self.spool_tree.delete(*self.spool_tree.get_children())
            for i,s in enumerate(self.spools):self.spool_tree.insert('','end',iid=str(i),values=(s.get('label',''),s.get('profile',''),f"{s.get('remaining_g',0):.1f}",f"{s.get('tare_g',0):.1f}",f"{s.get('initial_filament_g',0):.1f}"))
        def add_spool(self):
            if not self.records:messagebox.showinfo('Kein Profil','Laden Sie zuerst ein Filamentarchiv.',parent=self.root);return
            names=[display_name(p['data'],p['member']) for p in self.records]
            profile=simpledialog.askstring('Spule anlegen','Profilname (genau wie in der Tabelle):\n'+', '.join(names[:12]),parent=self.root)
            if not profile:return
            p=next((x for x in self.records if display_name(x['data'],x['member'])==profile),None)
            if not p:messagebox.showerror('Profil unbekannt','Profilname wurde nicht gefunden.',parent=self.root);return
            label=simpledialog.askstring('Spule anlegen','Spulenkennung (z.B. Eryone PLA Weiß #1):',parent=self.root)
            if not label:return
            vals=self.numeric_dialog('Spulengewicht', [('tare','Leere Spule g'),('initial','Filamentgewicht zu Beginn g')],{'tare':200,'initial':1000})
            if not vals:return
            self.spools.append({'id':str(time.time_ns()),'label':label,'profile':profile,'tare_g':vals['tare'],'initial_filament_g':vals['initial'],'remaining_g':vals['initial'],'consumption_log':[]})
            write_spools(self.spool_path,self.spools);self.refresh_spools()
        def consume_spool(self):
            sel=self.spool_tree.selection()
            if not sel:messagebox.showinfo('Spule','Bitte eine Spule auswählen.',parent=self.root);return
            idx=int(sel[0]);s=self.spools[idx]
            used=simpledialog.askfloat('Verbrauch erfassen',f"Verbrauch durch Druck (g) — Rest: {s['remaining_g']:.1f} g",minvalue=0.01,parent=self.root)
            if used is None:return
            s['remaining_g']=max(0,round(s['remaining_g']-used,3))
            s.setdefault('consumption_log',[]).append({'date':time.strftime('%Y-%m-%d %H:%M:%S'),'used_g':used})
            write_spools(self.spool_path,self.spools);self.refresh_spools()

    own_root = root is None
    if own_root: root=tk.Tk()
    app = App(root)
    if own_root: root.mainloop()
    return app


if __name__ == '__main__':
    if '--self-test' in sys.argv:
        source = next((a for a in sys.argv[1:] if not a.startswith('--')), None)
        if not source:
            print('Verwendung: python CrealityFilamentManager_K2Pro.py --self-test DATEI');sys.exit(2)
        print(_self_test(source))
    else:
        source = next((a for a in sys.argv[1:] if not a.startswith('--')), None)
        run_gui(source)
