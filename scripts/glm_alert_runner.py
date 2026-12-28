#!/usr/bin/env python3
"""Adaptador portable (Linux) del piloto de alertas GLM. BORRADOR: no activado.

Funciona igual en un equipo propio o en una máquina gratuita en la nube. Nada se
instala, contrata ni activa desde este repositorio. Las piezas:

- SqliteStore: estado y lease en SQLite, con transacciones. Ofrece compare-and-swap
  por versión y fencing: solo guarda quien todavía tiene el lease vigente. Es la
  misma interfaz que MemoryStore. Se usa con un único consumidor por máquina.
- run_once: un ciclo por minuto, con reloj real y límites estrictos:
    * cada descarga y cada envío tienen timeout de red (NET_TIMEOUT);
    * las descargas tienen presupuesto blando (FETCH_BUDGET), comprobado antes
      de iniciar cada pedido; las omitidas quedan como hueco, sin gastar intentos;
      una llamada ya iniciada puede superar ese presupuesto;
    * el ciclo coopera con el límite de 45 s (CYCLE_DEADLINE);
    * main() arma signal.alarm(HARD_LIMIT): a los 50 s el sistema mata el
      proceso aunque una llamada quede colgada. El lease (55 s) vence solo.
- SimulatedTransport: entrega SIMULADA a un archivo SQLite. Deduplica por
  (id, reenvío), igual que la clave de idempotencia de un proveedor, así que
  repetir tras una caída no duplica el aviso. Nunca envía nada real.
- check_health: vigía. Distingue ejecución completa, cobertura NOAA y avisos
  pendientes de aceptación simulada. No certifica recepción en el celular.
  Debe correr de forma independiente, idealmente en otra máquina.

Uso (sandbox):
  python3 scripts/glm_alert_runner.py ciclo  ESTADO.db SALIDA_SIMULADA.db DIR_POLITICA
  python3 scripts/glm_alert_runner.py vigia  ESTADO.db
"""
import datetime as dt
import importlib
import json
import pathlib
import signal
import sqlite3
import sys
import time
from contextlib import closing
import urllib.parse
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import glm_alert_service as svc  # noqa: E402
from glm_incident_replay import (BASE, MAX_SCENE_BYTES, hour_prefixes, iso,  # noqa: E402
                                 list_prefix, parse_utc, read_scene)

UTC = dt.timezone.utc
NET_TIMEOUT = 10                         # segundos por pedido HTTP
FETCH_BUDGET = dt.timedelta(seconds=25)  # presupuesto blando antes de iniciar cada descarga
LOOKBACK = dt.timedelta(minutes=16)      # escenas a listar: reintentos de 15 min incluidos
HARD_LIMIT = 50                          # segundos: SIGALRM mata el proceso (< LEASE_TTL 55)
MAX_SILENCE = dt.timedelta(minutes=3)    # vigía: sin ciclo correcto en 3 min = falla
# Vigía: una escena de 20 s que falta deja la ventana incompleta unos 4 min. Medido
# en datos reales (19, 20, 21 y 25-dic): 0-17 % de los minutos, en tramos de hasta 4.
# Solo es falla si NINGÚN ciclo correcto de los últimos 10 min tuvo cobertura completa
# (igual que DEGRADED_AFTER del servicio, que ya avisa de degradación al usuario).
COVERAGE_GRACE = svc.DEGRADED_AFTER


def real_clock():
    return dt.datetime.now(UTC)


class SqliteStore:
    """Estado + lease en SQLite. BEGIN IMMEDIATE serializa las escrituras entre procesos."""

    def __init__(self, path):
        self.path = str(path)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK (id = 1),"
                       " version INTEGER NOT NULL, body TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS lease (id INTEGER PRIMARY KEY CHECK (id = 1),"
                       " owner TEXT, expires TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS runs (at TEXT NOT NULL, outcome TEXT NOT NULL,"
                       " seconds REAL, detail TEXT)")
            db.execute("INSERT OR IGNORE INTO state VALUES (1, 0, ?)", (json.dumps(svc.new_state()),))
            db.execute("INSERT OR IGNORE INTO lease VALUES (1, NULL, NULL)")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        return _Tx(db)

    def acquire(self, owner, now, ttl):
        with self._db() as db:
            cur, exp = db.execute("SELECT owner, expires FROM lease WHERE id = 1").fetchone()
            if cur and cur != owner and exp and parse_utc(exp) > now:
                return False
            db.execute("UPDATE lease SET owner = ?, expires = ? WHERE id = 1", (owner, iso(now + ttl)))
            return True

    def release(self, owner):
        with self._db() as db:
            db.execute("UPDATE lease SET owner = NULL, expires = NULL WHERE id = 1 AND owner = ?", (owner,))

    def load(self):
        with self._db() as db:
            version, body = db.execute("SELECT version, body FROM state WHERE id = 1").fetchone()
        return json.loads(body), version

    def save(self, state, version, owner=None, at=None):
        with self._db() as db:
            current = db.execute("SELECT version FROM state WHERE id = 1").fetchone()[0]
            if current != version:
                raise svc.Conflict(f"versión {version} != {current}")
            if owner is not None:
                cur, exp = db.execute("SELECT owner, expires FROM lease WHERE id = 1").fetchone()
                if cur != owner or not exp or parse_utc(exp) <= at:
                    raise svc.Conflict("lease perdido (fencing)")
            db.execute("UPDATE state SET version = ?, body = ? WHERE id = 1",
                       (version + 1, json.dumps(state, ensure_ascii=False)))
            return version + 1

    def record_run(self, at, outcome, seconds, detail=None):
        with self._db() as db:
            db.execute("INSERT INTO runs VALUES (?, ?, ?, ?)", (iso(at), outcome, seconds, detail))
            db.execute("DELETE FROM runs WHERE at < ?", (iso(at - dt.timedelta(days=7)),))

    def snapshot(self, grace):
        with self._db() as db:
            return _read_snapshot(db, grace)

    def last_ok(self):
        with self._db() as db:
            # Un duplicate puede proceder del primer CAS de un ciclo que murió
            # antes de entregar/guardar: nunca renueva la salud de ejecución.
            row = db.execute("SELECT at FROM runs WHERE outcome = 'ok' "
                             "ORDER BY julianday(at) DESC, rowid DESC LIMIT 1").fetchone()
        return parse_utc(row[0]) if row and row[0] else None


def _read_snapshot(db, grace):
    """(estado, marcas «ok» recientes), en la transacción de lectura abierta en `db`.

    Marcas: los ciclos finalizados «ok» desde (último ok − grace), en orden; vacío si no hay.
    """
    body = db.execute("SELECT body FROM state WHERE id = 1").fetchone()
    state = json.loads(body[0]) if body else svc.new_state()
    rows = db.execute(
        "SELECT at FROM runs WHERE outcome = 'ok' AND julianday(at) >= "
        "(SELECT max(julianday(at)) FROM runs WHERE outcome = 'ok') - ? "
        "ORDER BY julianday(at), rowid", (grace.total_seconds() / 86400,)).fetchall()
    return state, [r[0] for r in rows]


class ReadOnlyStore:
    """Lector del vigía: SQLite en modo solo lectura (URI mode=ro). No crea tablas, no
    inserta y no toma el lock de escritura, así funciona con ReadOnlyPaths= de systemd.
    Estado y ciclos se leen en UNA transacción de lectura: instantánea coherente."""

    def __init__(self, path):
        self.path = pathlib.Path(path)

    def snapshot(self, grace):
        if not self.path.exists():
            raise FileNotFoundError(f"no existe la base de estado {self.path}")
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)) as db:
            db.execute("BEGIN")
            try:
                return _read_snapshot(db, grace)
            finally:
                db.execute("COMMIT")


class _Tx:
    """Transacción BEGIN IMMEDIATE: confirma al salir bien, revierte ante cualquier error."""

    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db.execute("BEGIN IMMEDIATE")
        return self.db

    def __exit__(self, kind, value, tb):
        try:
            self.db.execute("COMMIT" if kind is None else "ROLLBACK")
        finally:
            self.db.close()


class SimulatedTransport:
    """Entrega simulada con deduplicación tipo proveedor. NUNCA envía nada real."""

    def __init__(self, path):
        self.path = str(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS sent (dedup_key TEXT PRIMARY KEY, id TEXT,"
                       " text TEXT, at TEXT)")
            # Cada llamada, también las repetidas que el «proveedor» ignora: así se ve la dedup.
            db.execute("CREATE TABLE IF NOT EXISTS calls (dedup_key TEXT, at TEXT)")

    def __call__(self, message):
        key = f"{message['id']}#{message.get('resends', 0)}"
        with closing(sqlite3.connect(self.path, timeout=NET_TIMEOUT)) as db, db:
            db.execute("INSERT INTO calls VALUES (?, ?)", (key, iso(real_clock())))
            db.execute("INSERT OR IGNORE INTO sent VALUES (?, ?, ?, ?)",
                       (key, message["id"], message["text"], iso(real_clock())))

    def calls(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [k for (k,) in db.execute("SELECT dedup_key FROM calls ORDER BY rowid")]

    def sent(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT dedup_key, id, text FROM sent ORDER BY rowid").fetchall()


def noaa_lister(now, opener=urllib.request.urlopen):
    """[(clave, disponible)] de las escenas de los últimos LOOKBACK minutos."""
    start = now - LOOKBACK
    items = []
    for prefix in hour_prefixes(start, now):
        items += list_prefix(prefix, lambda url, timeout=None: opener(url, timeout=NET_TIMEOUT))
    out = []
    for key, modified, _size in items:
        try:
            _s, end = svc.scene_bounds(key)
        except ValueError:
            continue
        if end >= start:
            out.append((key, modified))
    return out


def noaa_download(key, opener=urllib.request.urlopen):
    """[(hora, km)] de una escena (calidad 0, <=150 km)."""
    with opener(BASE + urllib.parse.quote(key, safe="/"), timeout=NET_TIMEOUT) as res:
        raw = res.read(MAX_SCENE_BYTES + 1)
    if len(raw) > MAX_SCENE_BYTES:
        raise ValueError("escena supera límite")
    return [(t, km) for t, _a, _b, km in read_scene(raw)]


def prefetch(store, items, download, now, clock):
    """Descarga fuera del lease, con presupuesto blando. Devuelve (items, fetch, omitidas).

    Solo intenta las escenas que el estado guardado aún no tiene legibles (lectura sin
    lock: es una pista, la ingesta vuelve a comprobar), de la más nueva a la más vieja.
    Las que no entran en el presupuesto se quitan de los items: no gastan intentos y
    quedan como hueco (sin evidencia negativa). El presupuesto se comprueba antes
    de cada pedido, no interrumpe una descarga en curso; el límite duro es del proceso.
    """
    state, _ = store.load()
    done = {k for k, r in state["scenes"].items()
            if r["readable"] or r["attempts"] >= svc.MAX_SCENE_ATTEMPTS}
    results, skipped = {}, set()
    # Lo más reciente primero: es lo que decide un aviso. Lo que ya no se reintentaría
    # (fuera de los 15 min) no gasta presupuesto.
    for key, _avail in sorted(items, reverse=True):
        if key in done or now - svc.scene_bounds(key)[1] > svc.RETRY_SCENE_FOR:
            continue
        if clock() - now >= FETCH_BUDGET:
            skipped.add(key)
            continue
        try:
            results[key] = ("ok", download(key))
        except Exception as exc:  # noqa: BLE001 - la ingesta lo registra como intento fallido
            results[key] = ("error", exc)

    def fetch(key):
        kind, value = results.get(key, ("error", KeyError(key)))
        if kind == "error":
            raise value
        return value

    return [(k, a) for k, a in items if k not in skipped], fetch, len(skipped)


def run_once(store, lister, download, policy, transport, clock=real_clock):
    """Un ciclo completo con reloj real. Devuelve el resultado de run_cycle o 'error'."""
    now = clock()
    started = time.monotonic()
    detail = None
    try:
        items = [(k, a) for k, a in lister(now) if a <= now]
        items, fetch, skipped = prefetch(store, items, download, now, clock)
        elapsed = (clock() - now).total_seconds()
        if skipped or elapsed >= FETCH_BUDGET.total_seconds():
            detail = f"skipped={skipped}; prefetch_elapsed={elapsed:.1f}s"
        outcome = svc.run_cycle(store, items, fetch, policy, transport, now, clock=clock)
    except Exception as exc:  # noqa: BLE001 - se registra para el vigía y se informa
        outcome, detail = "error", f"{type(exc).__name__}: {str(exc)[:120]}"
    store.record_run(now, outcome, round(time.monotonic() - started, 2), detail)
    return outcome


def health(store, now, max_silence=MAX_SILENCE):
    """(estado, mensaje), estado: "verde", "amarillo" o "rojo".

    - Ejecución: último ciclo «ok» dentro de max_silence (los duplicate no cuentan).
    - Cobertura: la registrada por cada ciclo en su propio commit (coverage_log), tal
      como la vio en ese momento; nunca se recalcula con escenas que llegaron después.
      Un registro ausente es desconocido = sin cobertura. Amarillo desde el primer
      ciclo incompleto; rojo si ningún ciclo de los últimos COVERAGE_GRACE la tuvo.
    - Entrega simulada: un aviso pendiente de aceptación es rojo.
    «Verde» no significa ausencia de rayos ni recepción en el celular.
    """
    try:
        state, ok_times = store.snapshot(COVERAGE_GRACE)
    except (OSError, sqlite3.Error) as exc:
        return "rojo", f"no se pudo leer el estado: {type(exc).__name__}: {str(exc)[:120]}"
    if not ok_times:
        return "rojo", "sin ciclos correctos registrados"
    last = parse_utc(ok_times[-1])
    age = now - last
    execution_ok = dt.timedelta(0) <= age <= max_silence
    # Solo cuenta la cobertura de ciclos FINALIZADOS «ok» (misma marca temporal): un
    # ciclo que guardó el primer CAS y luego falló (error, caída, duplicate) no da gracia.
    finished = set(ok_times)
    log = {e["at"]: e for e in state.get("coverage_log", []) if e["at"] in finished}
    covered_now = log.get(iso(last), {}).get("complete") is True
    recent = [e for e in log.values() if last - COVERAGE_GRACE <= parse_utc(e["at"]) <= last]
    covered_recently = any(e.get("complete") is True for e in recent)
    pending = sum(1 for m in state["outbox"]
                  if m.get("pending_send") and not m.get("expired") and not m.get("acked"))
    if not execution_ok or not covered_recently or pending:
        status = "rojo"
    elif not covered_now:
        status = "amarillo"
    else:
        status = "verde"
    coverage = ("OK" if covered_now else
                "DEGRADADA (hubo cobertura completa en los últimos 10 min)" if covered_recently else
                "INCOMPLETA (sin cobertura completa observada en 10 min)")
    msg = (f"ejecución: último ciclo correcto hace {int(age.total_seconds())} s"
           f" ({'OK' if execution_ok else 'FALLA'}); cobertura NOAA: {coverage}; "
           f"entrega simulada: {pending} pendiente(s); recepción real no verificada; "
           f"no indica ausencia de rayos")
    return status, msg


def check_health(store, now, max_silence=MAX_SILENCE):
    """(sano, mensaje): sano salvo rojo. El amarillo se informa en el mensaje."""
    status, msg = health(store, now, max_silence)
    return status != "rojo", f"{status.upper()}: {msg}"


def main(argv):
    if len(argv) >= 2 and argv[0] == "vigia":
        status, msg = health(ReadOnlyStore(argv[1]), real_clock())  # nunca escribe
        print(f"{status.upper()}: {msg}")
        return {"verde": 0, "amarillo": 3}.get(status, 1)
    if len(argv) == 4 and argv[0] == "ciclo":
        signal.alarm(HARD_LIMIT)  # límite duro: acción por defecto de SIGALRM = terminar
        sys.path.insert(0, str(pathlib.Path(argv[3]).resolve()))
        policy = importlib.import_module("lightning_alert_policy").evaluate
        outcome = run_once(SqliteStore(argv[1]), noaa_lister, noaa_download, policy,
                           SimulatedTransport(argv[2]))
        print(outcome)
        return 0 if outcome in ("ok", "duplicate", "busy") else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
