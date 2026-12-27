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
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from glm_incident_replay import find_gaps, iso, parse_utc, scene_bounds  # noqa: E402

UTC = dt.timezone.utc
WINDOW = dt.timedelta(minutes=5)          # Igual que MAX_AGE de la política (#11).
ALLOWANCE = dt.timedelta(seconds=90)      # Demora normal NOAA (medida: ~20-40 s).
RETRY_SCENE_FOR = dt.timedelta(minutes=15)
MAX_SCENE_ATTEMPTS = 3
DEGRADED_AFTER = dt.timedelta(minutes=10)
CLOSE_AFTER = dt.timedelta(minutes=20)
RISK_FRESH = dt.timedelta(minutes=2)       # evidencia "actual" para reenviar un aviso
DEESCALATE_AFTER = dt.timedelta(minutes=15)  # nivel más bajo sostenido: se puede volver a avisar
KEEP_FLASHES = dt.timedelta(minutes=60)
KEEP_SCENES = dt.timedelta(hours=3)
BACKOFF = (30, 60, 120, 300, 600)         # segundos entre reintentos de entrega
ACK_TIMEOUT = dt.timedelta(minutes=5)     # aceptado sin ack: se reenvía (recordatorio)
MAX_RESENDS = 2
EXPIRE_AFTER = dt.timedelta(minutes=30)   # un aviso no entregado no se envía como actual
RANK = {"no_detection_within_50km": 0, "prealert": 1, "alert": 2, "immediate": 3}
TEXT = {
    # GLM detecta actividad eléctrica total: nunca decir «rayo a tierra».
    "prealert": "Prealerta: actividad eléctrica detectada por satélite a {km} km de Rosario ({hhmm}).",
    "alert": "ALERTA: actividad eléctrica a {km} km de Rosario ({hhmm}). Buscá refugio.",
    "immediate": "ALERTA INMEDIATA: actividad eléctrica a {km} km de Rosario ({hhmm}). Refugiate ya.",
    "degraded": "Servicio de rayos degradado desde {since}: cobertura satelital incompleta o "
                "sin datos. Esto NO significa que no haya peligro.",
    "closed": "Sin detecciones a 50 km durante 20 min con cobertura completa. "
              "No es un cese oficial; consultá INUMET.",
}


UY = dt.timezone(dt.timedelta(hours=-3))  # Uruguay, sin horario de verano


def _hhmm(when):
    return when.astimezone(UY).strftime("%H:%M")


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


def _scene_list(state):
    return sorted(({"start": parse_utc(r["start"]), "end": parse_utc(r["end"]), "readable": r["readable"]}
                   for r in state["scenes"].values()), key=lambda s: s["start"])


def observe(state, now):
    """Observación v2 para la política del PR #11 (238feff).

    detections: pares [hora real, km] sin recortar; la política filtra cada uno
    por edad (0-5 min), así un destello viejo nunca silencia uno reciente.
    coverage_end_utc: fin del intervalo verificado [now-5 min, now-90 s], solo
    si no hay huecos; si los hay, None (sin evidencia negativa).
    """
    start = now - WINDOW
    end = now - ALLOWANCE
    scenes = _scene_list(state)
    gaps = find_gaps(scenes, start, end)
    detections = [[t, km] for t, km, _ in state["flashes"] if parse_utc(t) <= now]
    return {"detections": detections,
            "coverage_complete": not gaps,
            "coverage_end_utc": None if gaps else iso(end),
            "has_data": bool(detections) or any(s["readable"] for s in scenes),
            "gaps": [[iso(a), iso(b)] for a, b in gaps]}


def quiet_verified(state, since, now):
    """Cierre: datos continuos y sin destellos <=50 km desde since-5 min (no por cadencia)."""
    start, end = since - WINDOW, now - ALLOWANCE
    if find_gaps(_scene_list(state), start, end):
        return False
    return not any(km <= 50 and start <= parse_utc(t) <= now for t, km, _ in state["flashes"])


def _enqueue(state, now, kind, level, km=None):
    msg_id = f"{iso(now)}-{kind}-{level}"
    if any(m["id"] == msg_id for m in state["outbox"]):
        return
    # Un aviso nuevo deja obsoletos los pendientes que ya no son ciertos: un nivel
    # reemplaza niveles menores y cierres viejos; un cierre reemplaza niveles pendientes.
    stale = {"level": ("level", "closed"), "closed": ("level",)}.get(kind, ())
    for m in state["outbox"]:
        # También los ya aceptados sin ack: así nunca se reenvían después del nuevo.
        if m["kind"] in stale and not m.get("expired") and not m["acked"]:
            m["expired"] = "superseded"
            _log(state, now, "superseded", id=m["id"], by=msg_id)
    state["outbox"].append({"id": msg_id, "kind": kind, "level": level,
                            "text": TEXT[level if kind == "level" else kind].format(
                                km=None if km is None else f"{km:.0f}", hhmm=_hhmm(now),
                                since=state["episode"]["degraded_since"]),
                            "created": iso(now), "attempts": 0, "next_try": iso(now),
                            "pending_send": True, "delivered": None, "accepted": [],
                            "received": None, "acked": None, "resends": 0, "expired": None,
                            "errors": []})
    _log(state, now, "enqueued", id=msg_id)


def _covered(state, rank):
    """¿Hay un aviso de nivel >= rank, de este episodio, todavía vigente (pendiente,
    aceptado dentro de su vigencia, o confirmado)? Un ascenso por encima del rango
    avisado se notifica aparte (rank > notified_rank)."""
    epoch = state["episode"].get("epoch")
    for m in state["outbox"]:
        if m["kind"] != "level" or RANK[m["level"]] < rank:
            continue
        if epoch and m["created"] < epoch:
            continue
        if m["acked"] or not m.get("expired"):
            return True
    return False


def _risk_supports(state, rank, now):
    risk = state["episode"].get("risk") or {}
    return (risk.get("rank") is not None and risk.get("at") is not None
            and now - parse_utc(risk["at"]) <= RISK_FRESH and risk["rank"] >= rank)


def decide(state, result, now):
    """Separa calidad de cobertura (degradado) de nivel de peligro."""
    ep = state["episode"]
    last = ep.get("last_eval")
    ep["last_eval"] = iso(now)
    if last and now - parse_utc(last) > WINDOW:
        # Evaluaciones perdidas (pulso, reinicio): ni calma ni descenso se pueden afirmar.
        ep["quiet_since"], ep["lower_since"], ep["lower_max"] = None, None, None
        _log(state, now, "evaluation_gap", since=last)
    level = result.get("level")
    degraded = level == "unknown" or result.get("degraded", True) is not False
    # Riesgo actual (separado del rango ya avisado): solo con evidencia de este ciclo.
    ep["risk"] = {"rank": None if level == "unknown" else RANK[level],
                  "km": result.get("closest_km"), "at": iso(now)}
    if degraded:
        # Sin cobertura completa nunca corren los plazos de cierre (20 min) ni de
        # descenso (15 min): ambos exigen evidencia continua.
        ep["quiet_since"], ep["lower_since"], ep["lower_max"] = None, None, None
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
    if ep["active"] and rank < ep["notified_rank"]:
        # Incidente 20-dic: la tormenta se alejó (17-33 km) y volvió a 0,2 km dentro del
        # mismo episodio. Tras 15 min por debajo del último nivel avisado, el umbral de
        # aviso baja al máximo observado en ese lapso; si vuelve a subir, se avisa otra vez.
        ep["lower_since"] = ep.get("lower_since") or iso(now)
        ep["lower_max"] = max(ep.get("lower_max") or 0, rank)
        if now - parse_utc(ep["lower_since"]) >= DEESCALATE_AFTER:
            _log(state, now, "deescalated", from_rank=ep["notified_rank"], to_rank=ep["lower_max"])
            ep["notified_rank"] = ep["lower_max"]
            ep["lower_since"], ep["lower_max"] = None, None
    else:
        ep["lower_since"], ep["lower_max"] = None, None
    if rank >= 1:
        ep["quiet_since"] = None
        if not ep["active"]:
            ep["epoch"] = iso(now)
        # Se avisa si sube el nivel, o si NO hay ningún aviso vigente que cubra este
        # peligro (anulado por risk_dropped, vencido, etc.): el rango avisado solo no basta.
        if not ep["active"] or rank > ep["notified_rank"] or not _covered(state, rank):
            ep["active"], ep["notified_rank"] = True, max(rank, ep["notified_rank"] if ep["active"] else rank)
            ep["lower_since"], ep["lower_max"] = None, None
            _enqueue(state, now, "level", level, result.get("closest_km"))
        return
    # no_detection_within_50km: la política (#11) solo lo da con cobertura completa.
    if ep["active"] and not degraded:
        ep["quiet_since"] = ep["quiet_since"] or iso(now)
        if (now - parse_utc(ep["quiet_since"]) >= CLOSE_AFTER
                and quiet_verified(state, parse_utc(ep["quiet_since"]), now)):
            _enqueue(state, now, "closed", "closed")
            ep.update(active=False, notified_rank=-1, quiet_since=None)


def _invalid_reason(state, m, now):
    """Vigencia de un aviso no confirmado, revalidada contra el estado actual."""
    ep = state["episode"]
    if now - parse_utc(m["created"]) > EXPIRE_AFTER:
        return "too_old"
    if m["kind"] == "level":
        if not ep["active"]:
            return "episode_ended"
        if RANK[m["level"]] < ep["notified_rank"]:
            return "superseded"
        risk = ep.get("risk") or {}
        fresh = (risk.get("rank") is not None and risk.get("at")
                 and now - parse_utc(risk["at"]) <= RISK_FRESH)
        # Un aviso ya aceptado NO se anula porque el riesgo baje un momento: sigue
        # cubriendo el peligro (evita avisos en ráfaga); solo se pospone su recordatorio.
        if not m["accepted"] and fresh and risk["rank"] < RANK[m["level"]]:
            # Primer envío demorado: el riesgo actual ya es menor. Sin datos recientes
            # se envía igual: el texto lleva la hora de la detección.
            return "risk_dropped"
    if m["kind"] == "degraded" and not ep["degraded_notified"]:
        return "recovered"
    if m["kind"] == "closed" and ep["active"]:
        return "superseded"
    return None


def expire_old(state, now):
    """Invalida avisos vencidos u obsoletos, aceptados o no, antes de decidir y de enviar."""
    ep = state["episode"]
    for m in state["outbox"]:
        if m.get("expired") or m["acked"]:
            continue
        reason = _invalid_reason(state, m, now)
        if not reason:
            continue
        m["expired"] = reason
        _log(state, now, "invalidated", id=m["id"], reason=reason)
        if (reason == "too_old" and m["kind"] == "level" and ep["active"]
                and RANK[m["level"]] >= ep["notified_rank"]):
            # Si el peligro persiste, decide() emite un aviso nuevo con hora y distancia actuales.
            ep["notified_rank"] = -1
            _log(state, now, "rearmed_after_expiry", id=m["id"])


def deliver(state, transport, now, deadline=None, clock=None):
    """Entrega al menos una vez: transport(message) -> None si el proveedor aceptó.

    message["id"] es estable entre reintentos y reenvíos: el transporte real debe
    usarlo como clave de idempotencia del proveedor cuando exista. Si el proceso cae
    entre la aceptación y save_state, el mensaje se reenviará con el mismo id.
    El historial de aceptaciones (accepted) se guarda aparte del estado de reintento
    (pending_send); la vigencia se revalida justo antes de cada envío.
    """
    expire_old(state, now)
    for m in state["outbox"]:
        if m.get("expired") or m["acked"]:
            continue
        if m["kind"] == "level" and m["accepted"] and not _risk_supports(state, RANK[m["level"]], now):
            # Recordatorio solo con evidencia actual del mismo peligro; si no, se pospone.
            if m["pending_send"]:
                m["pending_send"] = False
                _log(state, now, "reminder_postponed", id=m["id"])
            continue
        if not m["pending_send"]:
            # Aceptado por el proveedor sin confirmación del dispositivo: recordatorio.
            if (m["kind"] != "closed" and m["resends"] < MAX_RESENDS
                    and now - parse_utc(m["accepted"][-1]) >= ACK_TIMEOUT):
                m["resends"] += 1
                m["pending_send"], m["next_try"] = True, iso(now)
                _log(state, now, "resend_no_ack", id=m["id"], resend=m["resends"])
            else:
                continue
        if parse_utc(m["next_try"]) > now:
            continue
        reason = _invalid_reason(state, m, now)
        if reason:  # comprobación final, inmediatamente antes de enviar
            m["expired"] = reason
            _log(state, now, "invalidated", id=m["id"], reason=reason)
            continue
        if m["kind"] == "level" and m["accepted"]:
            # Recordatorio reformulado con la evidencia actual, mismo id.
            risk = state["episode"]["risk"]
            km = risk.get("km")
            m["text"] = "Recordatorio: " + TEXT[m["level"]].format(
                km="?" if km is None else f"{km:.0f}", hhmm=_hhmm(parse_utc(risk["at"])), since=None)
        if deadline is not None and (clock or (lambda: now))() >= deadline:
            # Límite duro del ciclo (antes de que venza el lease): lo pendiente queda
            # para el ciclo siguiente, que lo revalidará.
            _log(state, now, "deadline_reached", id=m["id"])
            break
        m["attempts"] += 1
        try:
            transport(m)
        except Exception as exc:  # noqa: BLE001
            wait = BACKOFF[min(m["attempts"] - 1, len(BACKOFF) - 1)]
            m["next_try"] = iso(now + dt.timedelta(seconds=wait))
            m["errors"].append({"at": iso(now), "error": f"{type(exc).__name__}: {str(exc)[:80]}"})
            _log(state, now, "delivery_failed", id=m["id"], attempt=m["attempts"])
            continue
        m["pending_send"] = False
        m["accepted"].append(iso(now))
        m["delivered"] = m["delivered"] or iso(now)
        _log(state, now, "delivered_to_provider", id=m["id"], attempt=m["attempts"])


def receipt(state, msg_id, now):
    """Recepción automática en el dispositivo (p. ej. la app la recibió). No es un ack:
    no prueba que una persona lo vio, así que no detiene los recordatorios."""
    for m in state["outbox"]:
        if m["id"] == msg_id and m["accepted"] and not m.get("received"):
            m["received"] = iso(now)
            _log(state, now, "received_on_device", id=msg_id)
            return True
    return False


def ack(state, msg_id, now):
    """Confirmación MANUAL de la persona (botón «Recibido»), distinta de la aceptación del
    proveedor y de la recepción automática en el dispositivo."""
    for m in state["outbox"]:
        if m["id"] == msg_id and not m["acked"] and m["accepted"]:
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


def evaluate_cycle(state, items, fetch, policy, now):
    """Fase 1 (sin envíos): ingesta, observación, política, vencimientos y decisión."""
    ingest(state, items, fetch, now)
    obs = observe(state, now)
    result = policy(obs, now) if obs["has_data"] else {"level": "unknown", "degraded": True}
    expire_old(state, now)
    decide(state, result, now)
    return obs, result


def step(state, items, fetch, policy, transport, now):
    obs, result = evaluate_cycle(state, items, fetch, policy, now)
    deliver(state, transport, now)
    return obs, result


class Conflict(Exception):
    """Otra invocación guardó el estado antes (compare-and-swap fallido)."""


class MemoryStore:
    """Almacén con versión y compare-and-swap, para pruebas. En el piloto, el equivalente
    es una escritura condicional (S3 If-Match con ETag, o DynamoDB con condición de
    versión); un rename local NO alcanza para S3 ni para invocaciones concurrentes."""

    def __init__(self, state=None):
        self.state, self.version = json.dumps(state or new_state()), 0
        self.lease = None  # (dueño, vence)

    def acquire(self, owner, now, ttl):
        """Exclusión mutua con vencimiento (lease). En el piloto: ítem DynamoDB con
        escritura condicional «libre o vencido», o un consumidor único."""
        if self.lease and self.lease[0] != owner and self.lease[1] > now:
            return False
        self.lease = (owner, now + ttl)
        return True

    def release(self, owner):
        if self.lease and self.lease[0] == owner:
            self.lease = None

    def load(self):
        return json.loads(self.state), self.version

    def save(self, state, version, owner=None, at=None):
        """CAS por versión y, si se da owner, fencing: solo guarda quien todavía tiene
        el lease vigente en `at`. Un dueño cuyo lease venció no puede pisar a otro."""
        if version != self.version:
            raise Conflict(f"versión {version} != {self.version}")
        if owner is not None and not (self.lease and self.lease[0] == owner and self.lease[1] > at):
            raise Conflict("lease perdido (fencing)")
        self.state, self.version = json.dumps(state), self.version + 1
        return self.version


LEASE_TTL = dt.timedelta(seconds=55)
CYCLE_DEADLINE = dt.timedelta(seconds=45)  # límite duro < LEASE_TTL (timeouts de red incluidos)


def run_cycle(store, items, fetch, policy, transport, now, cycle_id=None, owner=None, clock=None):
    """Un ciclo idempotente ante invocaciones repetidas (el planificador entrega al menos
    una vez). Orden: evaluar → guardar con CAS → enviar → guardar con CAS.
    - Misma invocación repetida (mismo cycle_id): se omite sin enviar nada.
    - Conflicto en el primer guardado: se aborta ANTES de enviar.
    - Conflicto en el segundo: lo enviado puede repetirse con el mismo id (clave de
      idempotencia del proveedor); se registra como limitación conocida.
    """
    cycle_id = cycle_id or iso(now.replace(second=0, microsecond=0))
    owner = owner or f"{cycle_id}-{uuid.uuid4().hex}"  # único por invocación
    # El lease cubre TODA la ventana cargar → evaluar → guardar → enviar → guardar:
    # una ejecución del minuto siguiente no puede intercalarse y enviar avisos viejos.
    # Si el proceso cae a mitad, el lease vence (55 s) y el siguiente ciclo retoma;
    # lo no marcado como aceptado se reintenta con el mismo id (idempotencia).
    if not store.acquire(owner, now, LEASE_TTL):
        return "busy"
    try:
        result = _locked_cycle(store, items, fetch, policy, transport, now, cycle_id, owner,
                               clock or (lambda: now))
    except Exception:
        store.release(owner)  # error controlado: se libera y se informa
        raise
    # Una caída dura (proceso muerto, BaseException) no llega aquí: el lease vence solo.
    store.release(owner)
    return result


def _locked_cycle(store, items, fetch, policy, transport, now, cycle_id, owner, clock):
    deadline = now + CYCLE_DEADLINE
    state, version = store.load()
    done = state.setdefault("cycles_done", [])
    if cycle_id in done:
        return "duplicate"
    obs, _ = evaluate_cycle(state, items, fetch, policy, now)
    # Cobertura observada EN ESTE ciclo, con lo disponible en `now`; se guarda en el
    # mismo commit. El vigía la lee tal cual: nunca la recalcula con escenas tardías.
    log = state.setdefault("coverage_log", [])
    log.append({"at": iso(now), "complete": bool(obs["has_data"] and obs["coverage_complete"]),
                "gaps": obs["gaps"]})
    del log[:-60]
    done.append(cycle_id)
    del done[:-240]
    if clock() >= deadline:
        return "deadline"  # evaluación demasiado lenta: no se guarda ni se envía
    version = store.save(state, version, owner, clock())
    # La vigencia de cada aviso se revalida dentro de deliver, justo antes de enviarlo.
    deliver(state, transport, now, deadline, clock)
    store.save(state, version, owner, clock())
    return "ok"


class FileTransport:
    """Transporte sandbox: añade cada mensaje a un archivo JSONL. Nunca envía nada."""

    def __init__(self, path):
        self.path = pathlib.Path(path)

    def __call__(self, message):
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": message["id"], "text": message["text"]}, ensure_ascii=False) + "\n")
