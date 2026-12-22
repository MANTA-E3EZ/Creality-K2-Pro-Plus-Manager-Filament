#!/usr/bin/env python3
"""Poll Moonraker history and debit completed jobs from the active spool (stdlib only)."""
import json
import math
import os
import tempfile
import urllib.request
from datetime import datetime

STOCK_PATH = "/mnt/UDISK/filament_stock.json"
SEEN_PATH = "/mnt/UDISK/filament_seen_jobs.json"
HISTORY_URL = "http://127.0.0.1:7125/server/history/list?limit=1000"


def atomic_json(path, value):
    directory = os.path.dirname(path) or "."
    fd, temp = tempfile.mkstemp(prefix="." + os.path.basename(path), suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n"); stream.flush(); os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        try: os.unlink(temp)
        except OSError: pass


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as stream: return json.load(stream)
    except FileNotFoundError: return default


def job_mass_mm(job):
    value = job.get("filament_used", 0)
    if isinstance(value, (int, float)):
        result = float(value)
    elif isinstance(value, list):
        result = sum(float(x.get("filament_used", x.get("length", 0))) if isinstance(x, dict) else float(x) for x in value)
    elif isinstance(value, dict):
        result = sum(float(x) for x in value.values())
    else: raise ValueError("unsupported filament_used value")
    if not math.isfinite(result) or result < 0: raise ValueError("invalid filament_used length")
    return result


def fetch_jobs(url=HISTORY_URL, timeout=8):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    result = payload.get("result", {})
    jobs = result.get("jobs", []) if isinstance(result, dict) else []
    if not isinstance(jobs, list): raise ValueError("Moonraker history result.jobs is not a list")
    return jobs


def process_jobs(jobs, stock_path=STOCK_PATH, seen_path=SEEN_PATH):
    stock = load_json(stock_path, {"active": None, "spools": {}})
    if not isinstance(stock, dict) or not isinstance(stock.get("spools"), dict): raise ValueError("Invalid stock JSON")
    seen_data = load_json(seen_path, {"job_ids": []})
    seen = set(str(x) for x in (seen_data.get("job_ids", []) if isinstance(seen_data, dict) else seen_data))
    processed = []
    for job in jobs:
        if not isinstance(job, dict) or str(job.get("status", "")).lower() not in ("completed", "complete"): continue
        job_id = job.get("job_id") or job.get("id")
        if job_id is None: continue
        job_id = str(job_id)
        if job_id in seen: continue
        active = stock.get("active")
        if active and active in stock["spools"]:
            spool = stock["spools"][active]
            density = float(spool.get("density", 1.24))
            used_mm = job_mass_mm(job)
            grams = math.pi * (1.75 / 2.0) ** 2 * used_mm * density / 1000.0
            before = float(spool.get("remaining_g", spool.get("total_g", 1000)))
            spool["remaining_g"] = max(0.0, before - grams)
            print("{} job={} active={} filament={:.2f} mm / {:.2f} g; rest={:.2f} g".format(datetime.now().isoformat(timespec="seconds"), job_id, active, used_mm, grams, spool["remaining_g"]))
        else:
            print("{} job={} abgeschlossen, kein aktives Filament; keine Abbuchung".format(datetime.now().isoformat(timespec="seconds"), job_id))
        seen.add(job_id); processed.append(job_id)
    if processed:
        # Persist the updated stock and processed-id ledger using atomic replacements.
        atomic_json(stock_path, stock)
        atomic_json(seen_path, {"job_ids": sorted(seen)})
    return processed


def main():
    try:
        jobs = fetch_jobs()
        result = process_jobs(jobs)
        print("History geprüft; neue Jobs verarbeitet: {}".format(len(result)))
    except Exception as exc:
        print("filament_tracker Fehler: {}".format(exc))
        raise

if __name__ == "__main__": main()
