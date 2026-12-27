#!/usr/bin/env python3
"""Reconstrucción de un período con los archivos GLM-L2-LCFA originales de NOAA.

Herramienta de auditoría, no de producción: no escribe en data/, no publica,
no notifica. Lee el bucket público noaa-goes19 (sin credenciales), recorre el
listado completo con continuation tokens, descarga cada escena una vez y guarda:

- flashes.csv: cada destello de calidad 0 a <=150 km de Rosario, con la hora
  real del primer evento (no la hora de la escena ni la de generación).
- scenes.csv: cada escena con su inicio, fin, LastModified de S3 (hora en que
  NOAA la dejó disponible) y si se pudo leer.
- summary.json: huecos de cobertura, primeros cruces de 50/25/10 km y
  latencias de disponibilidad.

Uso: python3 scripts/glm_incident_replay.py 2026-12-19T20:00Z 2026-12-19T23:30Z salida/
"""
import csv
import datetime as dt
import json
import math
import pathlib
import re
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

BASE = "https://noaa-goes19.s3.amazonaws.com/"
CENTER = (-34.312, -57.351)  # Igual que scripts/lightning.py
RADIUS_KM = 150
BANDS = (50, 25, 10)
SCENE_SECONDS = 20
MAX_SCENE_BYTES = 8_000_000
NAME = re.compile(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})(\d)_e(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})(\d)_")
UTC = dt.timezone.utc


def iso(x):
    return x.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_utc(text):
    value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("hora sin zona")
    return value.astimezone(UTC)


def scene_bounds(key):
    m = NAME.search(key)
    if not m:
        raise ValueError("nombre GLM sin tiempo")
    g = m.groups()

    def part(y, doy, hh, mm, ss, tenth):
        base = dt.datetime.strptime(y + doy + hh + mm + ss, "%Y%j%H%M%S").replace(tzinfo=UTC)
        return base + dt.timedelta(milliseconds=100 * int(tenth))
    return part(*g[:6]), part(*g[6:])


def distance_km(lat, lon):
    y, x = CENTER
    a = (math.sin(math.radians(lat - y) / 2) ** 2 + math.cos(math.radians(y)) *
         math.cos(math.radians(lat)) * math.sin(math.radians(lon - x) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(max(0, min(1, a))))


def list_prefix(prefix, opener=urllib.request.urlopen):
    """Listado completo (todas las páginas) con LastModified de cada objeto."""
    items, token = [], None
    while True:
        query = {"list-type": "2", "prefix": prefix, "max-keys": 1000}
        if token:
            query["continuation-token"] = token
        with opener(BASE + "?" + urllib.parse.urlencode(query), timeout=30) as res:
            root = ET.fromstring(res.read(4_000_000))
        for el in root.findall(".//{*}Contents"):
            key = el.findtext("{*}Key")
            if key and key.endswith(".nc"):
                items.append((key, parse_utc(el.findtext("{*}LastModified")), int(el.findtext("{*}Size") or 0)))
        if root.findtext(".//{*}IsTruncated", "false").lower() != "true":
            return items
        token = root.findtext(".//{*}NextContinuationToken")
        if not token:
            raise ValueError("listado truncado sin token")


def hour_prefixes(start, end):
    t = start.replace(minute=0, second=0, microsecond=0)
    while t <= end:
        yield f"GLM-L2-LCFA/{t.year}/{t.timetuple().tm_yday:03}/{t.hour:02}/"
        t += dt.timedelta(hours=1)


def select_scenes(items, start, end):
    """Deduplica por inicio de escena (se queda con la primera disponible)."""
    by_start = {}
    for key, modified, size in items:
        try:
            s, e = scene_bounds(key)
        except ValueError:
            continue
        if e <= start or s >= end:
            continue
        prev = by_start.get(s)
        if prev is None or modified < prev["modified"]:
            by_start[s] = {"key": key, "start": s, "end": e, "modified": modified, "size": size}
    return [by_start[s] for s in sorted(by_start)]


def find_gaps(scenes, start, end, tolerance=1.0):
    """Intervalos [desde, hasta) sin ninguna escena que los cubra."""
    gaps, cursor = [], start
    for sc in sorted(scenes, key=lambda sc: sc["start"]):
        if sc["start"] >= end:
            break  # escenas posteriores a la ventana no crean huecos dentro de ella
        if not sc.get("readable", True):
            continue
        if (sc["start"] - cursor).total_seconds() > tolerance:
            gaps.append((cursor, sc["start"]))
        cursor = max(cursor, sc["end"])
    if (end - cursor).total_seconds() > tolerance:
        gaps.append((cursor, end))
    return gaps


def read_scene(raw):
    """Devuelve [(hora_primer_evento, lat, lon, km)] de calidad 0 a <=150 km."""
    import netCDF4
    with tempfile.TemporaryDirectory() as directory:
        path = pathlib.Path(directory) / "scene.nc"
        path.write_bytes(raw)
        with netCDF4.Dataset(path, "r") as data:
            var = data.variables["flash_time_offset_of_first_event"]
            units = var.units  # "seconds since YYYY-MM-DD HH:MM:SS.fff"
            base = dt.datetime.strptime(units.split("since ")[1][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
            offsets = var[:]
            lat = data.variables["flash_lat"][:]
            lon = data.variables["flash_lon"][:]
            quality = data.variables["flash_quality_flag"][:]
            if not (len(offsets) == len(lat) == len(lon) == len(quality)):
                raise ValueError("arreglos GLM inconsistentes")
            out = []
            for off, a, b, q in zip(offsets, lat, lon, quality):
                if int(q) != 0:
                    continue
                a, b = float(a), float(b)
                if not (-90 <= a <= 90 and -180 <= b <= 180):
                    continue
                km = distance_km(a, b)
                if km <= RADIUS_KM:
                    out.append((base + dt.timedelta(seconds=float(off)), a, b, km))
            return out


def first_crossings(flashes):
    result = {}
    for band in BANDS:
        hit = next((f for f in sorted(flashes, key=lambda f: f["time"]) if f["km"] <= band), None)
        result[f"{band}km"] = None if hit is None else {
            "flash_utc": iso(hit["time"]), "km": round(hit["km"], 1),
            "available_utc": iso(hit["available"]),
            "provider_latency_s": round((hit["available"] - hit["time"]).total_seconds(), 1)}
    return result


def run(start, end, outdir, opener=urllib.request.urlopen):
    outdir = pathlib.Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    items = []
    for prefix in hour_prefixes(start, end):
        items += list_prefix(prefix, opener)
    scenes = select_scenes(items, start, end)
    flashes = []
    for i, sc in enumerate(scenes):
        try:
            with opener(BASE + urllib.parse.quote(sc["key"], safe="/"), timeout=60) as res:
                raw = res.read(MAX_SCENE_BYTES + 1)
            if len(raw) > MAX_SCENE_BYTES:
                raise ValueError("escena supera límite")
            found = read_scene(raw)
            sc["readable"], sc["flashes"] = True, len(found)
            for t, a, b, km in found:
                flashes.append({"time": t, "lat": a, "lon": b, "km": km,
                                "scene": sc["start"], "available": sc["modified"]})
        except Exception as exc:  # noqa: BLE001 - se registra, no se oculta
            sc["readable"], sc["flashes"], sc["error"] = False, None, f"{type(exc).__name__}: {str(exc)[:100]}"
        if i % 60 == 0:
            print(f"{i}/{len(scenes)} {iso(sc['start'])} destellos<=150km acumulados {len(flashes)}", flush=True)
    with open(outdir / "scenes.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["scene_start_utc", "scene_end_utc", "s3_last_modified_utc", "readable", "flashes_150km", "error", "key"])
        for sc in scenes:
            w.writerow([iso(sc["start"]), iso(sc["end"]), iso(sc["modified"]), sc["readable"],
                        sc["flashes"], sc.get("error", ""), sc["key"]])
    with open(outdir / "flashes.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["flash_first_event_utc", "lat", "lon", "km", "scene_start_utc", "available_utc"])
        for f in sorted(flashes, key=lambda f: f["time"]):
            w.writerow([iso(f["time"]), f"{f['lat']:.4f}", f"{f['lon']:.4f}", repr(f["km"]),
                        iso(f["scene"]), iso(f["available"])])
    gaps = find_gaps(scenes, start, end)
    lat = sorted((sc["modified"] - sc["end"]).total_seconds() for sc in scenes)
    summary = {
        "source": "NOAA GOES-19 GLM-L2-LCFA (bucket público noaa-goes19)",
        "center": CENTER, "start_utc": iso(start), "end_utc": iso(end),
        "scenes_listed": len(scenes),
        "scenes_expected": int((end - start).total_seconds() // SCENE_SECONDS),
        "scenes_unreadable": sum(not sc["readable"] for sc in scenes),
        "coverage_gaps": [{"from_utc": iso(a), "to_utc": iso(b), "seconds": (b - a).total_seconds()} for a, b in gaps],
        "flashes_150km": len(flashes),
        "flashes_by_band": {f"{b}km": sum(f["km"] <= b for f in flashes) for b in BANDS},
        "closest_km": round(min((f["km"] for f in flashes), default=float("nan")), 2) if flashes else None,
        "first_crossings": first_crossings(flashes),
        "availability_latency_s": {"min": lat[0], "median": lat[len(lat) // 2], "max": lat[-1]} if lat else None,
    }
    (outdir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    return summary


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    print(json.dumps(run(parse_utc(sys.argv[1]), parse_utc(sys.argv[2]), sys.argv[3]), indent=2, ensure_ascii=False))
