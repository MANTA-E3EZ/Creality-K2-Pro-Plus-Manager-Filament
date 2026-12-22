#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Creality Filament Manager: gemeinsame Umschalt-GUI für K2 Plus und K2 Pro."""
import sys
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from pathlib import Path
import filament_gui
import CrealityFilamentManager_K2Pro as k2pro

class ManagerLauncher:
    def __init__(self, root, initial_path=None):
        self.root=root; self.initial_path=initial_path; self.windows={}
        root.title('Creality Filament Manager')
        root.geometry('500x210'); root.resizable(False,False)
        box=ttk.Frame(root,padding=18); box.pack(fill='both',expand=True)
        ttk.Label(box,text='Creality Filament Manager',font=('TkDefaultFont',15,'bold')).pack(anchor='w')
        ttk.Label(box,text='Drucker / Modus wählen; Originaldateien werden nicht direkt bearbeitet.').pack(anchor='w',pady=(6,12))
        row=ttk.Frame(box); row.pack(fill='x')
        self.mode=tk.StringVar(value='K2 Plus')
        ttk.Label(row,text='Modus:').pack(side='left')
        ttk.Combobox(row,textvariable=self.mode,values=('K2 Plus','K2 Pro'),state='readonly',width=18).pack(side='left',padx=8)
        ttk.Button(row,text='Öffnen / wechseln',command=self.open_mode).pack(side='left')
        self.status=tk.StringVar(value='Bereit')
        ttk.Label(box,textvariable=self.status,wraplength=455).pack(anchor='w',pady=(14,0))
        ttk.Label(box,text='K2 Plus: lokale DB, SSH/SFTP, Bearbeiten, Kalibrierung, Neuanlage.\nK2 Pro: Bundle, Filter, Spulenverbrauch und Export.',justify='left').pack(anchor='w',pady=8)
        root.protocol('WM_DELETE_WINDOW',self.close_all)
    def open_mode(self):
        mode=self.mode.get()
        old=self.windows.get(mode)
        if old is not None:
            try:
                if old.winfo_exists(): old.deiconify();old.lift();return
            except tk.TclError: pass
        win=tk.Toplevel(self.root);self.windows[mode]=win
        win.protocol('WM_DELETE_WINDOW',lambda m=mode,w=win:self.close_mode(m,w))
        self.status.set(mode+' geöffnet. Umschalten erfolgt über diese Startauswahl.')
        if mode=='K2 Plus':
            win.title('Creality K2 Plus – Filamentdatenbank')
            win.geometry('1260x840');win.minsize(1050,700)
            try: filament_gui.FilamentApp(win)
            except Exception as e: win.destroy();messagebox.showerror('K2-Plus-Start fehlgeschlagen',str(e),parent=self.root)
        else:
            win.title('Creality Filament Manager — K2 Pro 0.4')
            win.geometry('1120x700')
            source=self.initial_path
            if not source:
                source=filedialog.askopenfilename(parent=self.root,title='K2-Pro-Profilarchiv wählen',filetypes=[('Creality printer bundle','*.creality_printer'),('ZIP-Archive','*.zip'),('Alle Dateien','*.*')])
            try: k2pro.run_gui(source,root=win)
            except Exception as e: win.destroy();messagebox.showerror('K2-Pro-Start fehlgeschlagen',str(e),parent=self.root)
    def close_mode(self,mode,win):
        try: win.destroy()
        except tk.TclError: pass
        self.windows.pop(mode,None);self.status.set(mode+' geschlossen.')
    def close_all(self):
        for win in list(self.windows.values()):
            try: win.destroy()
            except tk.TclError: pass
        self.root.destroy()

def main():
    root=tk.Tk(); source=next((a for a in sys.argv[1:] if not a.startswith('--')),None)
    ManagerLauncher(root,source);root.mainloop()
if __name__=='__main__':main()
