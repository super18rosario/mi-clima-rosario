#!/usr/bin/env python3
"""Prototipo (borrador) de servicio de alerta activa de rayos GLM, separado del panel.

NO está conectado a producción, no tiene workflow, no usa secretos y no envía
notificaciones reales: el único transporte incluido escribe en un archivo local
(sandbox). La decisión 50/25/10 km NO se define aquí: se inyecta la función
`evaluate(observation, now)` del módulo de política del PR #11
(scripts/lightning_alert_policy.py), para no duplicarla.

Ciclo (`step`), pensado para correr cada 1 minuto o por evento de NOAA:
1. ingest: escenas nuevas del listado S3, deduplicadas por clave y por inicio;
   las ilegibles se reintentan (máx. 3 veces, hasta 15 min).
2. observe: ventana de 5 min por hora real de cada destello; cobertura completa
   solo si escenas legibles cubren toda la ventana (huecos detectados).
3. decide: máquina de estados de episodio; escala al instante, avisa de
   degradación y solo cierra el episodio tras 20 min con cobertura completa
   sin detecciones (texto explícito: no es un cese oficial).
4. deliver: bandeja de salida idempotente con reintentos con backoff, registro
   de cada intento, reenvío si no hay confirmación (ack) del dispositivo,
   expiración de avisos viejos y estado guardado de forma atómica.
"""
import datetime as dt
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from glm_incident_replay import find_gaps, iso, parse_utc, scene_bounds  # noqa: E402

UTC = dt.timezone.utc
WINDOW = dt.timedelta(minutes=5)          # Igual que MAX_AGE de la política (#11).
ALLOWANCE = dt.timedelta(seconds=90)      # Demora normal NOAA (medida: ~20-40 s).
RETRY_SCENE_FOR = dt.timedelta(minutes=15)
MAX_SCENE_ATTEMPTS = 3
DEGRADED_AFTER = dt.timedelta(minutes=10)
CLOSE_AFTER = dt.timedelta(minutes=20)
KEEP_FLASHES = dt.timedelta(minutes=60)
KEEP_SCENES = dt.timedelta(hours=3)
BACKOFF = (30, 60, 120, 300, 600)         # segundos entre reintentos de entrega
ACK_TIMEOUT = dt.timedelta(minutes=5)     # aceptado sin ack: se reenvía (recordatorio)
MAX_RESENDS = 2
EXPIRE_AFTER = dt.timedelta(minutes=30)   # un aviso no entregado no se envía como actual
RANK = {"no_detection_within_50km": 0, "prealert": 1, "alert": 2, "immediate": 3}
TEXT = {
    "prealert": "Prealerta: rayos detectados por satélite a {km} km de Rosario.",
    "alert": "ALERTA: rayos a {km} km de Rosario. Buscá refugio.",
    "immediate": "ALERTA INMEDIATA: rayos a {km} km de Rosario. Refugiate ya.",
    "degraded": "Servicio de rayos degradado desde {since}: cobertura satelital incompleta o "
                "sin datos. Esto NO significa que no haya peligro.",
    "closed": "Sin detecciones a 50 km durante 20 min con cobertura completa. "
              "No es un cese oficial; consultá INUMET.",
}


def new_state():
    return {"schema": 1, "scenes": {}, "flashes": [], "outbox": [], "log": [],
            "episode": {"active": False, "notified_rank": -1, "quiet_since": None,
                        "degraded_since": None, "degraded_notified": False}}


def _log(state, now, event, **data):
    state["log"].append({"at": iso(now), "event": event, **data})
    del state["log"][:-2000]


def ingest(state, items, fetch, now):
    """items: [(key, available_utc)]; fetch(key) -> [(flash_utc, km)] o excepción."""
    for key, available in sorted(items, key=lambda kv: kv[0]):
        try:
            start, end = scene_bounds(key)
        except ValueError:
            continue
        if now - end > KEEP_SCENES:
            continue
        rec = state["scenes"].get(key)
        if rec is None:
            if any(r["start"] == iso(start) and r["readable"] for r in state["scenes"].values()):
                _log(state, now, "duplicate_scene", key=key)
                continue
            rec = state["scenes"][key] = {"start": iso(start), "end": iso(end), "available": iso(available),
                                          "readable": False, "attempts": 0}
        if rec["readable"] or rec["attempts"] >= MAX_SCENE_ATTEMPTS or now - end > RETRY_SCENE_FOR:
            continue
        rec["attempts"] += 1
        try:
            found = fetch(key)
        except Exception as exc:  # noqa: BLE001 - se registra y se reintenta
            _log(state, now, "scene_error", key=key, attempt=rec["attempts"], error=type(exc).__name__)
            continue
        rec["readable"], rec["read_at"] = True, iso(now)
        # Precisión completa: no redondear antes de clasificar (límites 50/25/10).
        state["flashes"].extend([iso(t), float(km), key] for t, km in found)
    state["scenes"] = {k: r for k, r in state["scenes"].items() if now - parse_utc(r["end"]) <= KEEP_SCENES}
    state["flashes"] = [f for f in state["flashes"] if now - parse_utc(f[0]) <= KEEP_FLASHES]


def observe(state, now):
    """Observación para la política: destellos con hora real en la ventana."""
    # La política (#11) toma como edad la del destello MÁS ANTIGUO y rechaza >5 min:
    # la ventana debe empezar exactamente en now-5 min o todo pasa a 'unknown'.
    start = now - WINDOW
    end = now - ALLOWANCE
    scenes = sorted(({"start": parse_utc(r["start"]), "end": parse_utc(r["end"]), "readable": r["readable"]}
                     for r in state["scenes"].values()), key=lambda s: s["start"])
    gaps = find_gaps(scenes, start, end)
    recent = [(parse_utc(t), km) for t, km, _ in state["flashes"] if start <= parse_utc(t) <= now]
    readable_ends = [s["end"] for s in scenes if s["readable"]]
    if recent:
        observed = min(t for t, _ in recent)
    elif readable_ends:
        observed = max(readable_ends)
    else:
        observed = None
    return {"observed_at_utc": iso(observed) if observed else None,
            "coverage_complete": not gaps,
            "distances_km": [km for _, km in recent],
            "gaps": [[iso(a), iso(b)] for a, b in gaps]}


def _enqueue(state, now, kind, level, km=None):
    msg_id = f"{iso(now)}-{kind}-{level}"
    if any(m["id"] == msg_id for m in state["outbox"]):
        return
    if kind == "level":  # un aviso mayor deja obsoletos los menores aún no entregados
        for m in state["outbox"]:
            if m["kind"] == "level" and not m["delivered"] and not m.get("expired"):
                m["expired"] = "superseded"
                _log(state, now, "superseded", id=m["id"], by=msg_id)
    state["outbox"].append({"id": msg_id, "kind": kind, "level": level,
                            "text": TEXT[level if kind == "level" else kind].format(
                                km=None if km is None else f"{km:.0f}",
                                since=state["episode"]["degraded_since"]),
                            "created": iso(now), "attempts": 0, "next_try": iso(now),
                            "delivered": None, "acked": None, "resends": 0,
                            "expired": None, "errors": []})
    _log(state, now, "enqueued", id=msg_id)


def decide(state, result, now):
    """Separa calidad de cobertura (degradado) de nivel de peligro."""
    ep = state["episode"]
    level = result.get("level")
    degraded = level == "unknown" or result.get("degraded", True) is not False
    if degraded:
        # Sin cobertura completa nunca corre el plazo de cierre (20 min continuos).
        ep["quiet_since"] = None
        ep["degraded_since"] = ep["degraded_since"] or iso(now)
        if not ep["degraded_notified"] and now - parse_utc(ep["degraded_since"]) >= DEGRADED_AFTER:
            ep["degraded_notified"] = True
            _enqueue(state, now, "degraded", "degraded")
    else:
        if ep["degraded_notified"]:
            _log(state, now, "recovered", after=ep["degraded_since"])
        ep["degraded_since"], ep["degraded_notified"] = None, False
    if level == "unknown":
        return
    rank = RANK[level]
    if rank >= 1:
        ep["quiet_since"] = None
        if not ep["active"] or rank > ep["notified_rank"]:
            ep["active"], ep["notified_rank"] = True, rank
            _enqueue(state, now, "level", level, result.get("closest_km"))
        return
    # no_detection_within_50km: la política (#11) solo lo da con cobertura completa.
    if ep["active"] and not degraded:
        ep["quiet_since"] = ep["quiet_since"] or iso(now)
        if now - parse_utc(ep["quiet_since"]) >= CLOSE_AFTER:
            _enqueue(state, now, "closed", "closed")
            ep.update(active=False, notified_rank=-1, quiet_since=None)


def deliver(state, transport, now):
    """Entrega al menos una vez: transport(message) -> None si el proveedor aceptó.

    message["id"] es estable entre reintentos y reenvíos: el transporte real debe
    usarlo como clave de idempotencia del proveedor cuando exista. Si el proceso cae
    entre la aceptación y save_state, el mensaje se reenviará con el mismo id.
    """
    for m in state["outbox"]:
        if m.get("expired") or m["acked"]:
            continue
        if m["delivered"]:
            # Aceptado por el proveedor sin confirmación del dispositivo: recordatorio.
            if (m["kind"] != "closed" and m["resends"] < MAX_RESENDS
                    and now - parse_utc(m["delivered"]) >= ACK_TIMEOUT):
                m["resends"] += 1
                m["delivered"], m["next_try"] = None, iso(now)
                _log(state, now, "resend_no_ack", id=m["id"], resend=m["resends"])
            else:
                continue
        if now - parse_utc(m["created"]) > EXPIRE_AFTER:
            m["expired"] = "too_old"
            _log(state, now, "expired", id=m["id"])
            continue
        if parse_utc(m["next_try"]) > now:
            continue
        m["attempts"] += 1
        try:
            transport(m)
        except Exception as exc:  # noqa: BLE001
            wait = BACKOFF[min(m["attempts"] - 1, len(BACKOFF) - 1)]
            m["next_try"] = iso(now + dt.timedelta(seconds=wait))
            m["errors"].append({"at": iso(now), "error": f"{type(exc).__name__}: {str(exc)[:80]}"})
            _log(state, now, "delivery_failed", id=m["id"], attempt=m["attempts"])
            continue
        m["delivered"] = iso(now)
        _log(state, now, "delivered_to_provider", id=m["id"], attempt=m["attempts"])


def ack(state, msg_id, now):
    """Confirmación del dispositivo (distinta de la aceptación del proveedor)."""
    for m in state["outbox"]:
        if m["id"] == msg_id and not m["acked"] and (m["delivered"] or m["resends"]):
            m["acked"] = iso(now)
            _log(state, now, "acked", id=msg_id)
            return True
    return False


def save_state(state, path):
    """Escritura atómica (archivo temporal + rename): nunca deja un estado a medias."""
    path = pathlib.Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_state(path):
    path = pathlib.Path(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else new_state()


def step(state, items, fetch, policy, transport, now):
    ingest(state, items, fetch, now)
    obs = observe(state, now)
    result = policy(obs, now) if obs["observed_at_utc"] else {"level": "unknown", "degraded": True}
    decide(state, result, now)
    deliver(state, transport, now)
    return obs, result


class FileTransport:
    """Transporte sandbox: añade cada mensaje a un archivo JSONL. Nunca envía nada."""

    def __init__(self, path):
        self.path = pathlib.Path(path)

    def __call__(self, message):
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": message["id"], "text": message["text"]}, ensure_ascii=False) + "\n")
