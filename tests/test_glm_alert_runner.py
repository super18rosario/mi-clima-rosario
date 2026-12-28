"""Pruebas del adaptador portable del piloto. Sin red, sin secretos, sin envíos reales.

Incluye pruebas con procesos reales: un ciclo muerto con SIGKILL a mitad de la entrega
y otro detenido por el límite duro (SIGALRM). En ambos, el ciclo siguiente retoma
sin duplicar avisos.
"""
import datetime as dt
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import glm_alert_runner as run  # noqa: E402
import glm_alert_service as svc  # noqa: E402
from test_glm_alert_service import key_at  # noqa: E402

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 21, 23, 40, tzinfo=UTC)


def scenes(now, minutes=16, latency=11, skip=()):
    out, t = [], now - dt.timedelta(minutes=minutes)
    t = t.replace(second=0, microsecond=0)
    while t + dt.timedelta(seconds=20 + latency) <= now:
        if t not in skip:
            out.append((key_at(t), t + dt.timedelta(seconds=20 + latency)))
        t += dt.timedelta(seconds=20)
    return out


def policy(obs, now):
    """Doble mínimo de la política: ≤25 km en 5 min = alerta; sin datos = desconocido."""
    recent = [km for t, km in obs["detections"]
              if dt.timedelta(0) <= now - svc.parse_utc(t) <= dt.timedelta(minutes=5)]
    if any(km <= 25 for km in recent):
        return {"level": "alert", "closest_km": min(recent), "degraded": False}
    if obs["coverage_complete"]:
        return {"level": "no_detection_within_50km", "closest_km": None, "degraded": False}
    return {"level": "unknown", "closest_km": None, "degraded": True}


def flash_in_last_scene(now):
    """Un destello a 14 km en la escena más reciente visible en `now`."""
    last = scenes(now)[-1][0]
    start, _ = svc.scene_bounds(last)
    return lambda key: [(start + dt.timedelta(seconds=5), 14.0)] if key == last else []


class Clock:
    def __init__(self, start, step=dt.timedelta(0)):
        self.t, self.step = start, step

    def __call__(self):
        value = self.t
        self.t += self.step
        return value


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = pathlib.Path(self.dir.name) / "estado.db"
        self.out = pathlib.Path(self.dir.name) / "salida.db"
        self.store = run.SqliteStore(self.db)
        self.transport = run.SimulatedTransport(self.out)


class SqliteStoreTests(Base):
    def test_cas_rejects_stale_version(self):
        state, version = self.store.load()
        self.store.save(state, version)
        with self.assertRaises(svc.Conflict):
            self.store.save(state, version)

    def test_lease_exclusive_until_expiry(self):
        self.assertTrue(self.store.acquire("a", T0, svc.LEASE_TTL))
        self.assertFalse(self.store.acquire("b", T0 + dt.timedelta(seconds=54), svc.LEASE_TTL))
        self.assertTrue(self.store.acquire("b", T0 + dt.timedelta(seconds=56), svc.LEASE_TTL))

    def test_fencing_rejects_owner_with_expired_lease(self):
        self.store.acquire("a", T0, svc.LEASE_TTL)
        state, version = self.store.load()
        with self.assertRaises(svc.Conflict):
            self.store.save(state, version, "a", T0 + dt.timedelta(seconds=56))
        self.store.acquire("b", T0 + dt.timedelta(seconds=56), svc.LEASE_TTL)
        with self.assertRaises(svc.Conflict):
            self.store.save(state, version, "a", T0 + dt.timedelta(seconds=30))
        self.assertEqual(self.store.save(state, version, "b", T0 + dt.timedelta(seconds=60)), version + 1)

    def test_state_survives_reopen(self):
        state, version = self.store.load()
        state["marca"] = "x"
        self.store.save(state, version)
        self.assertEqual(run.SqliteStore(self.db).load()[0]["marca"], "x")

    def test_transaction_rolls_back_writes_made_before_an_error(self):
        state, version = self.store.load()
        with self.assertRaises(RuntimeError):
            with self.store._db() as db:
                db.execute("UPDATE state SET version = 99 WHERE id = 1")
                raise RuntimeError("caída a mitad de la transacción")
        self.assertEqual(self.store.load()[1], version)

    def test_failed_transaction_leaves_previous_state(self):
        state, version = self.store.load()
        state["marca"] = object()  # no serializable: falla dentro de la transacción
        with self.assertRaises(TypeError):
            self.store.save(state, version)
        self.assertEqual(self.store.load()[1], version)


class RunOnceTests(Base):
    def test_alert_delivered_with_real_clock_interface(self):
        now = T0
        out = run.run_once(self.store, scenes, flash_in_last_scene(now), policy, self.transport, Clock(now))
        self.assertEqual(out, "ok")
        sent = self.transport.sent()
        self.assertEqual(len(sent), 1)
        self.assertIn("actividad eléctrica a 14 km", sent[0][2])
        self.assertNotIn("rayo", sent[0][2].lower())

    def test_same_minute_twice_is_duplicate_and_sends_nothing_new(self):
        dl = flash_in_last_scene(T0)
        run.run_once(self.store, scenes, dl, policy, self.transport, Clock(T0))
        out = run.run_once(self.store, scenes, dl, policy, self.transport, Clock(T0 + dt.timedelta(seconds=5)))
        self.assertEqual(out, "duplicate")
        self.assertEqual(len(self.transport.sent()), 1)

    def test_fetch_budget_skips_scenes_without_spending_attempts(self):
        clock, calls = Clock(T0), []

        def slow(key):  # cada descarga tarda 10 s de reloj
            calls.append(key)
            clock.t += dt.timedelta(seconds=10)
            return []

        out = run.run_once(self.store, scenes, slow, policy, self.transport, clock)
        self.assertEqual(out, "ok")
        self.assertEqual(len(calls), 3)  # 0, 10 y 20 s; a los 30 s se superó FETCH_BUDGET (25 s)
        self.assertEqual(calls, sorted(calls, reverse=True))  # lo más reciente primero
        self.assertEqual(calls[0], scenes(T0)[-1][0])
        state, _ = self.store.load()
        attempted = {k: r for k, r in state["scenes"].items() if r["attempts"]}
        self.assertEqual(sorted(attempted), sorted(calls))  # las omitidas no gastan intentos
        self.assertTrue(all(r["attempts"] == 1 and r["readable"] for r in attempted.values()))
        self.assertFalse(svc.observe(state, T0)["coverage_complete"])  # quedan como hueco
        retryable = [k for k, _ in scenes(T0) if T0 - svc.scene_bounds(k)[1] <= svc.RETRY_SCENE_FOR]
        self.assertEqual(self._last_run()[3], f"skipped={len(retryable) - 3}; prefetch_elapsed=30.0s")

    def test_slow_evaluation_hits_deadline_saves_and_sends_nothing(self):
        clock = Clock(T0)

        def slow_policy(obs, now):
            clock.t += dt.timedelta(seconds=50)
            return policy(obs, now)

        out = run.run_once(self.store, scenes, flash_in_last_scene(T0), slow_policy, self.transport, clock)
        self.assertEqual(out, "deadline")
        self.assertEqual(self.transport.sent(), [])
        self.assertEqual(self.store.load()[1], 0)
        self.assertEqual(self._last_run()[1], "deadline")

    def test_lease_lost_during_cycle_is_fenced_and_sends_nothing(self):
        clock = Clock(T0)

        def stalled_policy(obs, now):
            clock.t += dt.timedelta(seconds=40)   # bajo el límite cooperativo de 45 s...
            return policy(obs, now)

        real_save = self.store.save

        def save_late(state, version, owner=None, at=None):
            return real_save(state, version, owner, at + dt.timedelta(seconds=20))  # ...pero el lease venció

        self.store.save = save_late
        out = run.run_once(self.store, scenes, flash_in_last_scene(T0), stalled_policy, self.transport, clock)
        self.assertEqual(out, "error")
        self.assertIn("fencing", self._last_run()[3])
        self.assertEqual(self.transport.sent(), [])

    def test_lister_failure_is_recorded_for_watchdog(self):
        def broken(now):
            raise TimeoutError("NOAA no responde")

        out = run.run_once(self.store, broken, None, policy, self.transport, Clock(T0))
        self.assertEqual(out, "error")
        self.assertIn("TimeoutError", self._last_run()[3])
        self.assertFalse(run.check_health(self.store, T0)[0])

    def test_gap_from_missing_scene_never_reports_no_detection(self):
        now = T0
        missing = scenes(now)[-8][1] - dt.timedelta(seconds=31)
        run.run_once(self.store, lambda n: scenes(n, skip={missing}), lambda k: [], policy,
                     self.transport, Clock(now))
        state, _ = self.store.load()
        self.assertFalse(svc.observe(state, now)["coverage_complete"])

    def _last_run(self):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT at, outcome, seconds, detail FROM runs ORDER BY rowid DESC").fetchone()


class WatchdogTests(Base):
    def test_no_runs_is_unhealthy(self):
        self.assertEqual(run.check_health(self.store, T0), (False, "ROJO: sin ciclos correctos registrados"))

    def test_recent_ok_is_healthy_and_old_ok_is_not(self):
        self.assertEqual(run.run_once(self.store, scenes, lambda k: [], policy,
                                      self.transport, Clock(T0)), "ok")
        self.assertTrue(run.check_health(self.store, T0 + dt.timedelta(minutes=2))[0])
        self.assertFalse(run.check_health(self.store, T0 + dt.timedelta(minutes=4))[0])

    def test_errors_and_deadlines_do_not_count_as_alive(self):
        self.store.record_run(T0, "ok", 0.5)
        for i in range(1, 6):
            self.store.record_run(T0 + dt.timedelta(minutes=i), "error", 0.1, "x")
            self.store.record_run(T0 + dt.timedelta(minutes=i, seconds=30), "deadline", 45)
        self.assertFalse(run.check_health(self.store, T0 + dt.timedelta(minutes=5))[0])

    def test_duplicate_after_first_cas_does_not_refresh_execution(self):
        state, version = self.store.load()
        state["cycles_done"] = [svc.iso(T0)]
        self.store.save(state, version)
        out = run.run_once(self.store, scenes, lambda k: [], policy,
                           self.transport, Clock(T0 + dt.timedelta(seconds=56)))
        self.assertEqual(out, "duplicate")
        self.assertIsNone(self.store.last_ok())
        self.assertFalse(run.check_health(self.store, T0 + dt.timedelta(seconds=56))[0])

    def test_duplicate_cannot_extend_previous_success(self):
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(T0))
        self.store.record_run(T0 + dt.timedelta(minutes=4), "duplicate", 0.1)
        self.assertEqual(self.store.last_ok(), T0)
        self.assertFalse(run.check_health(self.store, T0 + dt.timedelta(minutes=4))[0])

    def test_ok_without_data_is_unhealthy(self):
        self.assertEqual(run.run_once(self.store, lambda n: [], lambda k: [], policy,
                                      self.transport, Clock(T0)), "ok")
        healthy, msg = run.check_health(self.store, T0)
        self.assertFalse(healthy)
        self.assertIn("cobertura NOAA: INCOMPLETA", msg)

    def test_ok_with_pending_provider_failure_is_unhealthy(self):
        def failing(message):
            raise TimeoutError("proveedor desconectado")
        self.assertEqual(run.run_once(self.store, scenes, flash_in_last_scene(T0), policy,
                                      failing, Clock(T0)), "ok")
        healthy, msg = run.check_health(self.store, T0)
        self.assertFalse(healthy)
        self.assertIn("cobertura NOAA: OK", msg)
        self.assertIn("entrega simulada: 1 pendiente", msg)

    def test_no_pending_is_not_confirmation_of_phone_receipt(self):
        run.run_once(self.store, scenes, flash_in_last_scene(T0), policy,
                     self.transport, Clock(T0))
        healthy, msg = run.check_health(self.store, T0)
        self.assertTrue(healthy)
        self.assertIn("recepción real no verificada", msg)

    def test_future_run_is_not_healthy(self):
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(T0))
        self.assertFalse(run.check_health(self.store, T0 - dt.timedelta(seconds=1))[0])

    def test_brief_noaa_gap_is_not_an_alarm(self):
        # Medido en datos reales: falta una escena de 20 s y la ventana queda incompleta ~5 min.
        missing = T0 - dt.timedelta(minutes=2)
        for i in range(-3, 1):
            run.run_once(self.store, lambda n: scenes(n, skip={missing}), lambda k: [], policy,
                         self.transport, Clock(T0 + dt.timedelta(minutes=i)))
        healthy, msg = run.check_health(self.store, T0)
        self.assertTrue(healthy, msg)
        self.assertEqual(run.health(self.store, T0)[0], "amarillo")
        self.assertIn("cobertura NOAA: DEGRADADA", msg)

    def test_persistent_noaa_outage_is_an_alarm(self):
        stop = T0
        for i in range(0, 14):
            now = T0 + dt.timedelta(minutes=i)
            run.run_once(self.store, lambda n: [x for x in scenes(n) if x[1] <= stop], lambda k: [],
                         policy, self.transport, Clock(now))
        now = T0 + dt.timedelta(minutes=13)
        healthy, msg = run.check_health(self.store, now)
        self.assertFalse(healthy)
        self.assertIn("cobertura NOAA: INCOMPLETA", msg)
        self.assertIn("ejecución: último ciclo correcto hace 0 s (OK)", msg)

    def _late(self, n):
        """Escenas de t-2 y t-1 min aún no llegaron en t (llegan al minuto siguiente)."""
        late = {n - dt.timedelta(minutes=2), n - dt.timedelta(minutes=1)}
        return [x for x in scenes(n) if svc.scene_bounds(x[0])[0] not in late]

    def test_late_scenes_never_count_as_coverage_seen_in_real_time(self):
        # Reproducción de la auditoría W1 (ChatGPT, 27-dic): 14 ciclos «ok», ninguno con
        # cobertura completa en su momento; recalcular con el estado actual daba verde.
        for i in range(14):
            now = T0 + dt.timedelta(minutes=i)
            self.assertEqual(run.run_once(self.store, self._late, lambda k: [], policy,
                                          self.transport, Clock(now)), "ok")
            state, _ = self.store.load()
            self.assertFalse(state["coverage_log"][-1]["complete"])
            status, msg = run.health(self.store, now)
            self.assertEqual(status, "rojo", f"minuto {i}: {msg}")
            self.assertIn("INCOMPLETA", msg)

    def test_real_recovery_turns_green(self):
        for i in range(3):
            run.run_once(self.store, self._late, lambda k: [], policy, self.transport,
                         Clock(T0 + dt.timedelta(minutes=i)))
        now = T0 + dt.timedelta(minutes=3)
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(now))
        self.assertEqual(run.health(self.store, now)[0], "verde")

    def test_exact_ten_minute_grace_window(self):
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(T0))
        stop = T0
        # NOAA deja de publicar en T0. El minuto 1 todavía tiene la ventana cubierta; desde
        # el 2 falta cobertura: amarillo hasta 10 min después del último ciclo completo (11).
        for i in range(1, 14):
            now = T0 + dt.timedelta(minutes=i)
            run.run_once(self.store, lambda n: [x for x in scenes(n) if x[1] <= stop], lambda k: [],
                         policy, self.transport, Clock(now))
            expected = "verde" if i == 1 else "amarillo" if i <= 11 else "rojo"
            self.assertEqual(run.health(self.store, now)[0], expected, f"minuto {i}")

    def test_failed_cycle_coverage_does_not_grant_grace(self):
        # Auditoría ChatGPT 27-dic: t0 guarda cobertura completa en el primer CAS y el
        # segundo CAS falla (error, sin last_ok); t+1 es «ok» pero incompleto → rojo.
        real_save, calls = self.store.save, []

        def second_cas_fails(state, version, owner=None, at=None):
            calls.append(version)
            if len(calls) == 2:
                raise svc.Conflict("segundo CAS interrumpido")
            return real_save(state, version, owner, at)

        self.store.save = second_cas_fails
        self.assertEqual(run.run_once(self.store, scenes, lambda k: [], policy, self.transport,
                                      Clock(T0)), "error")
        self.store.save = real_save
        state, _ = self.store.load()
        self.assertTrue(state["coverage_log"][-1]["complete"])  # sí se guardó la observación
        nxt = T0 + dt.timedelta(minutes=2)
        missing = T0  # en la ventana del ciclo siguiente; todavía no visible en t0
        self.assertEqual(run.run_once(self.store, lambda n: scenes(n, skip={missing}), lambda k: [],
                                      policy, self.transport, Clock(nxt)), "ok")
        self.assertFalse(self.store.load()[0]["coverage_log"][-1]["complete"])
        status, msg = run.health(self.store, nxt)
        self.assertEqual(status, "rojo", msg)

    def test_duplicate_cycle_coverage_does_not_grant_grace(self):
        state, version = self.store.load()
        state["cycles_done"] = [svc.iso(T0)]
        state["coverage_log"] = [{"at": svc.iso(T0), "complete": True, "gaps": []}]
        self.store.save(state, version)
        self.assertEqual(run.run_once(self.store, scenes, lambda k: [], policy, self.transport,
                                      Clock(T0)), "duplicate")
        nxt = T0 + dt.timedelta(minutes=2)
        missing = T0
        run.run_once(self.store, lambda n: scenes(n, skip={missing}), lambda k: [], policy,
                     self.transport, Clock(nxt))
        self.assertFalse(self.store.load()[0]["coverage_log"][-1]["complete"])
        self.assertEqual(run.health(self.store, nxt)[0], "rojo")

    def test_vigia_unit_accepts_yellow_exit_code(self):
        unit = (ROOT / "docs" / "alertas-rayos" / "piloto-linux" / "glm-vigia.service").read_text()
        self.assertIn("SuccessExitStatus=3", unit)

    def test_missing_coverage_record_is_unknown(self):
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(T0))
        state, version = self.store.load()
        state["coverage_log"] = []  # datos históricos sin indicador
        self.store.save(state, version)
        self.assertEqual(run.health(self.store, T0)[0], "rojo")

    def test_cli_exit_code_yellow(self):
        now = run.real_clock().replace(second=0, microsecond=0)
        missing = now - dt.timedelta(minutes=2)  # todavía no visible en el ciclo anterior (now-3)
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(now - dt.timedelta(minutes=3)))
        run.run_once(self.store, lambda n: scenes(n, skip={missing}), lambda k: [], policy,
                     self.transport, Clock(now))
        cmd = [sys.executable, str(ROOT / "scripts" / "glm_alert_runner.py"), "vigia", str(self.db)]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 3, res.stdout)
        self.assertTrue(res.stdout.startswith("AMARILLO"))

    def test_cli_exit_codes(self):
        cmd = [sys.executable, str(ROOT / "scripts" / "glm_alert_runner.py"), "vigia", str(self.db)]
        self.assertEqual(subprocess.run(cmd, capture_output=True).returncode, 1)
        now = run.real_clock()
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(now))
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout)


class FindGapsWindowTests(unittest.TestCase):
    def test_missing_scene_after_window_is_not_a_gap_inside_it(self):
        from glm_incident_replay import find_gaps
        start, end = T0 - dt.timedelta(minutes=5), T0 - dt.timedelta(seconds=90)
        sc = [{"start": svc.scene_bounds(k)[0], "end": svc.scene_bounds(k)[1], "readable": True}
              for k, _ in scenes(T0, minutes=6) if svc.scene_bounds(k)[0] != T0 - dt.timedelta(seconds=60)]
        self.assertEqual(find_gaps(sc, start, end), [])
        inside = [s for s in sc if s["start"] != T0 - dt.timedelta(minutes=3)]
        self.assertEqual(len(find_gaps(inside, start, end)), 1)

    def test_unsorted_input_gives_same_result(self):
        from glm_incident_replay import find_gaps
        start, end = T0 - dt.timedelta(minutes=5), T0 - dt.timedelta(seconds=90)
        sc = [{"start": svc.scene_bounds(k)[0], "end": svc.scene_bounds(k)[1], "readable": True}
              for k, _ in scenes(T0, minutes=6)]
        self.assertEqual(find_gaps(list(reversed(sc)), start, end), find_gaps(sc, start, end))


def _unprivileged():
    """Prefijo para correr como usuario sin privilegios (root ignora los permisos de archivo)."""
    if os.geteuid() != 0:
        return []
    if shutil.which("setpriv"):
        return ["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups"]
    return None


class ReadOnlyWatchdogTests(Base):
    """Auditoría ChatGPT 28-dic: el vigía corre con ReadOnlyPaths=; nunca debe escribir."""

    def _cli(self, db):
        prefix = _unprivileged()
        if prefix is None:
            self.skipTest("no hay forma de correr como usuario sin privilegios")
        cmd = prefix + [sys.executable, str(ROOT / "scripts" / "glm_alert_runner.py"), "vigia", str(db)]
        return subprocess.run(cmd, capture_output=True, text=True)

    def _read_only(self):
        os.chmod(self.db, 0o444)
        os.chmod(self.dir.name, 0o555)
        self.addCleanup(os.chmod, self.dir.name, 0o755)

    def _bytes(self):
        return self.db.read_bytes(), os.stat(self.db).st_mtime_ns

    def test_green_on_read_only_database_and_directory(self):
        now = run.real_clock()
        self.assertEqual(run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(now)), "ok")
        self._read_only()
        before = self._bytes()
        res = self._cli(self.db)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue(res.stdout.startswith("VERDE"), res.stdout)
        self.assertEqual(res.stderr, "")
        self.assertEqual(self._bytes(), before)  # ni un byte cambiado

    def test_yellow_on_read_only_database(self):
        now = run.real_clock().replace(second=0, microsecond=0)
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(now - dt.timedelta(minutes=3)))
        run.run_once(self.store, lambda n: scenes(n, skip={now - dt.timedelta(minutes=2)}), lambda k: [],
                     policy, self.transport, Clock(now))
        self._read_only()
        res = self._cli(self.db)
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertTrue(res.stdout.startswith("AMARILLO"), res.stdout)

    def test_red_on_read_only_database_without_cycles(self):
        self._read_only()
        res = self._cli(self.db)
        self.assertEqual(res.returncode, 1)
        self.assertTrue(res.stdout.startswith("ROJO: sin ciclos correctos"), res.stdout)
        self.assertEqual(res.stderr, "")

    def test_missing_database_is_red_without_traceback_and_creates_nothing(self):
        missing = pathlib.Path(self.dir.name) / "no-existe.db"
        res = self._cli(missing)
        self.assertEqual(res.returncode, 1)
        self.assertTrue(res.stdout.startswith("ROJO: no se pudo leer el estado"), res.stdout)
        self.assertNotIn("Traceback", res.stderr)
        self.assertFalse(missing.exists())

    def test_corrupt_database_is_red_without_traceback(self):
        bad = pathlib.Path(self.dir.name) / "corrupta.db"
        bad.write_bytes(b"esto no es sqlite" * 100)
        res = self._cli(bad)
        self.assertEqual(res.returncode, 1)
        self.assertTrue(res.stdout.startswith("ROJO: no se pudo leer el estado"), res.stdout)
        self.assertNotIn("Traceback", res.stderr)

    def test_read_only_store_cannot_write_even_as_root(self):
        run.run_once(self.store, scenes, lambda k: [], policy, self.transport, Clock(T0))
        before = self._bytes()
        reader = run.ReadOnlyStore(self.db)
        state, ok_times = reader.snapshot(run.COVERAGE_GRACE)
        self.assertEqual(ok_times, [svc.iso(T0)])
        self.assertEqual(run.health(reader, T0)[0], "verde")
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("INSERT INTO runs VALUES ('x', 'ok', 0, NULL)")
        self.assertEqual(self._bytes(), before)

    def test_reader_and_writer_give_same_verdict(self):
        for i in range(3):
            run.run_once(self.store, scenes, lambda k: [], policy, self.transport,
                         Clock(T0 + dt.timedelta(minutes=i)))
        when = T0 + dt.timedelta(minutes=2)
        self.assertEqual(run.health(run.ReadOnlyStore(self.db), when), run.health(self.store, when))


class NoaaListerTests(unittest.TestCase):
    def test_lists_recent_scenes_with_network_timeout(self):
        now = T0
        recent, old = key_at(now - dt.timedelta(minutes=2)), key_at(now - dt.timedelta(minutes=40))
        seen = []

        class Res:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n=-1):
                return self.body

        def opener(url, timeout=None):
            seen.append(timeout)
            body = "".join(f"<Contents><Key>{k}</Key><LastModified>{svc.iso(now)}</LastModified>"
                           f"<Size>1</Size></Contents>" for k in (recent, old))
            return Res(f"<ListBucketResult><IsTruncated>false</IsTruncated>{body}</ListBucketResult>".encode())

        items = run.noaa_lister(now, opener)
        self.assertEqual([k for k, _ in items], [recent])
        self.assertTrue(seen and all(t == run.NET_TIMEOUT for t in seen))


CHILD = textwrap.dedent("""
    import datetime as dt, sys, time, signal
    sys.path.insert(0, {scripts!r}); sys.path.insert(0, {tests!r})
    import glm_alert_runner as run
    from test_glm_alert_runner import scenes, flash_in_last_scene, policy, Clock, T0
    transport = run.SimulatedTransport({out!r})

    def hanging(message):
        transport(message)              # el proveedor ACEPTÓ...
        open({marker!r}, "w").close()
        time.sleep(120)                 # ...y el proceso queda colgado antes de guardar

    if {alarm}:
        signal.alarm({alarm})
    run.run_once(run.SqliteStore({db!r}), scenes, flash_in_last_scene(T0), policy, hanging, Clock(T0))
""")


@unittest.skipUnless(hasattr(signal, "SIGKILL"), "requiere señales POSIX")
class RestartTests(Base):
    def _child(self, alarm=0):
        marker = pathlib.Path(self.dir.name) / "aceptado"
        code = CHILD.format(scripts=str(ROOT / "scripts"), tests=str(ROOT / "tests"), out=str(self.out),
                            marker=str(marker), db=str(self.db), alarm=alarm)
        proc = subprocess.Popen([sys.executable, "-c", code])
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        for _ in range(300):
            if marker.exists() or proc.poll() is not None:
                break
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "el proceso hijo no llegó a la entrega")
        return proc

    def _resume_and_check(self):
        # Mismo minuto: el lease del proceso muerto sigue vigente → no se intercala.
        busy = run.run_once(self.store, scenes, flash_in_last_scene(T0), policy, self.transport,
                            Clock(T0 + dt.timedelta(seconds=30)))
        self.assertEqual(busy, "busy")
        # Minuto siguiente: el lease (55 s) venció; se retoma y se reenvía con el mismo id.
        nxt = T0 + dt.timedelta(minutes=1)
        out = run.run_once(self.store, scenes, flash_in_last_scene(T0), policy, self.transport, Clock(nxt))
        self.assertEqual(out, "ok")
        sent = self.transport.sent()
        self.assertEqual(len(sent), 1, sent)  # deduplicado: el aviso llega UNA vez
        calls = self.transport.calls()
        self.assertEqual(calls, [sent[0][0]] * 2)  # sí hubo reenvío, con la misma clave
        state, _ = self.store.load()
        alerts = [m for m in state["outbox"] if m["kind"] == "level"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["id"], sent[0][1])
        self.assertTrue(alerts[0]["accepted"])
        self.assertFalse(alerts[0]["pending_send"])

    def test_sigkill_mid_delivery_then_resume_without_duplicate(self):
        proc = self._child()
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(10)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        self._resume_and_check()

    def test_hard_limit_kills_hung_process_then_resume(self):
        proc = self._child(alarm=2)  # en producción HARD_LIMIT = 50 s
        proc.wait(15)
        self.assertEqual(proc.returncode, -signal.SIGALRM)
        self._resume_and_check()

    def test_hard_limit_below_lease(self):
        self.assertLess(run.HARD_LIMIT, svc.LEASE_TTL.total_seconds())
        self.assertLess(svc.CYCLE_DEADLINE.total_seconds(), run.HARD_LIMIT)
        self.assertLess(run.FETCH_BUDGET, svc.CYCLE_DEADLINE)


if __name__ == "__main__":
    unittest.main()
