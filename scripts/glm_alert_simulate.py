#!/usr/bin/env python3
"""Simula, minuto a minuto, el servicio de alerta sobre una reconstrucción GLM real.

Entrada: carpeta generada por glm_incident_replay.py (scenes.csv, flashes.csv).
Cada escena solo se "ve" a partir de su LastModified real en S3, como la vería
un servicio en vivo. La política se importa del PR #11 (lightning_alert_policy)
desde la carpeta indicada; no se copia aquí. Transporte sandbox: ningún envío real.

Uso: python3 scripts/glm_alert_simulate.py replay/ carpeta_con_politica/ [cadencia_s] [sin-ack]
"""
import csv
import datetime as dt
import importlib
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import glm_alert_service as svc  # noqa: E402
from glm_incident_replay import parse_utc  # noqa: E402


def load_replay(folder):
    folder = pathlib.Path(folder)
    scenes = [r for r in csv.DictReader(open(folder / "scenes.csv"))]
    start_to_key = {r["scene_start_utc"]: r["key"] for r in scenes}
    # Solo las escenas legibles tienen lista de destellos (aunque sea vacía). Una ilegible
    # no está en el diccionario: fetch falla y queda como hueco, nunca como «sin rayos».
    flashes = {r["key"]: [] for r in scenes if r["readable"] == "True"}
    for r in csv.DictReader(open(folder / "flashes.csv")):
        flashes[start_to_key[r["scene_start_utc"]]].append((parse_utc(r["flash_first_event_utc"]), float(r["km"])))
    return scenes, flashes


def replay_fetch(flashes):
    """fetch para el servicio: escena ilegible (ausente de `flashes`) = error de lectura."""
    def fetch(key):
        if key not in flashes:
            raise ValueError("escena ilegible en la reconstrucción")
        return flashes[key]
    return fetch


def simulate(scenes, flashes, policy, start, end, cadence_s=60, outbox_path=None, fail_until=None, device_acks=True):
    state = svc.new_state()
    sent = []

    def transport(message):
        if fail_until and now < fail_until:
            raise ConnectionError("fallo simulado del proveedor")
        sent.append({"id": message["id"], "at": svc.iso(now), "text": message["text"]})
        if outbox_path:
            svc.FileTransport(outbox_path)(message)

    timeline = []
    now = start
    while now <= end:
        visible = [(r["key"], parse_utc(r["s3_last_modified_utc"])) for r in scenes
                   if parse_utc(r["s3_last_modified_utc"]) <= now]
        obs, result = svc.step(state, visible, replay_fetch(flashes), policy, transport, now)
        if device_acks:  # el dispositivo confirma en el mismo ciclo; sin ack habría reenvíos
            for m in state["outbox"]:
                if m["delivered"] and not m["acked"]:
                    svc.ack(state, m["id"], now)
        timeline.append({"at": svc.iso(now), "level": result.get("level"),
                         "closest_km": result.get("closest_km"), "complete": obs["coverage_complete"]})
        now += dt.timedelta(seconds=cadence_s)
    return state, sent, timeline


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sys.path.insert(0, sys.argv[2])
    policy = importlib.import_module("lightning_alert_policy").evaluate
    cadence = int(sys.argv[3]) if len(sys.argv) > 3 else 60
    scenes, flashes = load_replay(sys.argv[1])
    t0 = min(parse_utc(r["scene_start_utc"]) for r in scenes)
    t1 = max(parse_utc(r["s3_last_modified_utc"]) for r in scenes)
    acks = not (len(sys.argv) > 4 and sys.argv[4] == "sin-ack")
    state, sent, timeline = simulate(scenes, flashes, policy, t0, t1, cadence, device_acks=acks)
    print(json.dumps({"cadence_s": cadence, "device_acks": acks, "messages": sent,
                      "levels_seen": sorted({t["level"] for t in timeline}),
                      "log_tail": state["log"][-5:]}, indent=2, ensure_ascii=False))
