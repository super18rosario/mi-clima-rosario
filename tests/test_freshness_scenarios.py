"""Escenarios de cola para el pulso de frescura (simulación determinista, sin red).

Modela la concurrencia de GitHub Actions para el grupo «mi-clima-publicar»:
como máximo una ejecución activa y una pendiente; una nueva llegada reemplaza
(cancela) a la pendiente. Usa las funciones reales de scripts/freshness_gate.py
en el mismo orden que los workflows: «decidir» al llegar el pulso (fuera de la
cola) y «revalidar» al tomar la cola. Cron y manual no pasan por la compuerta.
"""
import datetime as dt
import pathlib
import random
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import freshness_gate as gate

T0 = dt.datetime(2026, 12, 13, 0, 0, tzinfo=dt.timezone.utc)
DURATION = {"clima": 3, "rayos": 1}   # minutos (máx. medido: 3,2 y 0,8)


def at(minute):
    return T0 + dt.timedelta(minutes=minute)


class World:
    def __init__(self, clima=-60, rayos=-30, obs=-60 * 17, pages_reachable=True,
                 source_down=None, corrupt=()):
        self.main = {"clima": at(clima), "rayos": at(rayos)}
        for kind in corrupt:
            self.main[kind] = None
        self.pages = dict(self.main)
        self.obs = at(obs)
        self.pages_reachable = pages_reachable
        self.source_down = source_down or (lambda kind, minute: False)
        self.active = None          # (run, fin)
        self.pending = None
        self.log = []               # (minuto, evento, workflow, origen)
        self.obs_done = []

    def pages_time(self, kind):
        return self.pages[kind] if self.pages_reachable else None

    # --- eventos -------------------------------------------------------
    def pulse(self, minute):
        for kind in ("clima", "rayos"):
            run, _, _ = gate.decide(kind, at(minute), self.main[kind], self.pages_time(kind), self.obs)
            if run:
                self.enqueue(minute, {"kind": kind, "origin": "pulso", "daily": False})

    def cron(self, minute, kind, daily=False):
        self.enqueue(minute, {"kind": kind, "origin": "cron-diario" if daily else "cron", "daily": daily})

    def enqueue(self, minute, run):
        self.log.append((minute, "llega", run["kind"], run["origin"]))
        if self.active is None:
            self.acquire(minute, run)
        else:
            if self.pending is not None:
                self.log.append((minute, "cancelada", self.pending["kind"], self.pending["origin"]))
            self.pending = run

    def acquire(self, minute, run):
        kind = run["kind"]
        if run["origin"] == "pulso":
            go, _ = gate.revalidate(kind, at(minute), self.main[kind], self.pages_time(kind), self.obs)
            if not go:
                self.log.append((minute, "omitida", kind, run["origin"]))
                return self.next_pending(minute)
        run["start"] = minute
        self.active = (run, minute + DURATION[kind])
        self.log.append((minute, "inicia", kind, run["origin"]))

    def next_pending(self, minute):
        run, self.pending = self.pending, None
        if run is not None:
            self.acquire(minute, run)

    def tick(self, minute):
        if self.active and self.active[1] <= minute:
            run, _ = self.active
            self.active = None
            self.finish(minute, run)
            self.next_pending(minute)

    def finish(self, minute, run):
        kind, start = run["kind"], run["start"]
        if self.source_down(kind, start):
            self.log.append((minute, "falla", kind, run["origin"]))
            return
        self.main[kind] = at(start)
        if kind == "clima" and (run["daily"] or run["origin"] == "manual"
                                or gate.observation_pending(at(start), self.obs)):
            self.obs = at(start)
            self.obs_done.append(start)
        self.pages = dict(self.main)       # publica todo data/ tras sincronizar main
        self.log.append((minute, "termina", kind, run["origin"]))

    # --- utilidades de verificación ------------------------------------
    def ages(self, kind, minute):
        t = self.main[kind]
        return None if t is None else (at(minute) - t).total_seconds() / 60

    def count(self, event, kind=None, origin=None):
        return sum(1 for _, e, k, o in self.log
                   if e == event and (kind is None or k == kind) and (origin is None or o == origin))


def run_world(world, minutes, pulses, crons=()):
    """pulses: minutos de pulso; crons: (minuto, workflow, diario)."""
    pulses, crons = set(pulses), sorted(crons)
    worst = {"clima": 0, "rayos": 0}
    for minute in range(minutes):
        world.tick(minute)
        for c_minute, kind, daily in crons:
            if c_minute == minute:
                world.cron(minute, kind, daily)
        if minute in pulses:
            world.pulse(minute)
        if minute > 240:   # tras el arranque
            for kind in worst:
                age = world.ages(kind, minute)
                if age is not None:
                    worst[kind] = max(worst[kind], age)
    return worst


def jittered_pulses(minutes, seed, period=10, jitter=4, drop=0.0):
    rng = random.Random(seed)
    out, t = [], 7
    while t < minutes:
        if rng.random() >= drop:
            out.append(int(t))
        t += period + rng.uniform(-jitter, jitter)
    return out


class CollisionTests(unittest.TestCase):
    def collide(self, rayos_main):
        """06:20 rayos (cron, 5 min) activo; 06:23 cron diario de clima pendiente;
        06:24 llegan los pulsos (clima y, si está en ventana, rayos)."""
        w = World(clima=6 * 60 - 60, rayos=rayos_main, obs=-60 * 17)
        DURATION["rayos"] = 5
        try:
            run_world(w, 6 * 60 + 23, pulses=[], crons=[(6 * 60 + 20, "rayos", False)])
            self.assertEqual(w.active[0]["kind"], "rayos")
            w.cron(6 * 60 + 23, "clima", daily=True)
            w.pulse(6 * 60 + 24)
            self.assertEqual(w.count("cancelada", "clima", "cron-diario"), 1, w.log)
            run_world_from(w, 6 * 60 + 24, 12 * 60, pulses=range(6 * 60 + 27, 12 * 60, 10))
        finally:
            DURATION["rayos"] = 1
        return w

    def test_clima_pulse_replaces_daily_cron_and_does_the_observation(self):
        w = self.collide(rayos_main=6 * 60 - 140)      # rayos fuera de ventana
        self.assertEqual(w.obs_done[0], 6 * 60 + 25, w.log)   # 2 min de atraso
        self.assertGreaterEqual(w.count("omitida", "clima", "pulso"), 1, w.log)  # duplicado absorbido

    def test_rayos_pulse_replaces_daily_cron_and_clima_recovers_observation(self):
        w = self.collide(rayos_main=6 * 60 - 90)      # rayos en ventana: reemplaza a ambos
        self.assertEqual(w.count("cancelada", "clima", "pulso"), 1, w.log)
        self.assertGreaterEqual(w.count("omitida", "rayos", "pulso"), 1, w.log)  # ya actualizado
        self.assertTrue(w.obs_done, w.log)
        self.assertLessEqual(w.obs_done[0] - (6 * 60 + 23), 30, w.log)

    def test_without_self_healing_the_daily_observation_would_be_lost(self):
        # Control negativo: si la compuerta no considerara la observación pendiente,
        # el cron diario reemplazado se perdería todo el día.
        original = gate.observation_pending
        gate.observation_pending = lambda now, fetched: False
        try:
            w = self.collide(rayos_main=6 * 60 - 90)
        finally:
            gate.observation_pending = original
        self.assertEqual(w.obs_done, [], w.log)

    def test_three_days_of_pulses_and_crons_with_jitter_keep_both_fresh(self):
        minutes = 3 * 24 * 60
        rng = random.Random(7)
        crons = []
        for day in range(3):
            base = day * 1440
            for h in (0, 3, 9, 12, 15, 18, 21):           # clima cada 3 h, con demoras
                if rng.random() < 0.4:
                    crons.append((base + h * 60 + 23 + rng.randint(0, 120), "clima", False))
            if rng.random() < 0.5:                          # el cron diario a veces no corre
                crons.append((base + 6 * 60 + 23 + rng.randint(0, 60), "clima", True))
            for h in range(24):
                if rng.random() < 0.1:
                    crons.append((base + h * 60 + 46 + rng.randint(0, 50), "rayos", False))
        crons = [c for c in crons if c[0] < minutes]
        w = World()
        worst = run_world(w, minutes, jittered_pulses(minutes, seed=3), crons)
        # Frescura: umbral + una ventana + espera de un pulso con jitter + duración.
        self.assertLessEqual(worst["rayos"], 80 + gate.WINDOW + 14 + 3, worst)
        self.assertLessEqual(worst["clima"], 210 + gate.WINDOW + 14 + 3, worst)
        # Observación diaria todos los días, aunque falte o se cancele el cron.
        for day in range(3):
            due = day * 1440 + 6 * 60 + 23
            self.assertTrue(any(due <= m <= due + 60 for m in w.obs_done), (day, w.obs_done))
        # Ejecuciones reales acotadas (no 144 por día).
        self.assertLessEqual(w.count("inicia", "rayos", "pulso"), 3 * 20)
        self.assertLessEqual(w.count("inicia", "clima", "pulso"), 3 * 10)


class ReducedLightningGapTests(unittest.TestCase):
    def test_regular_pulses_reduce_maximum_age_of_last_scene(self):
        # Reproducir el desfase observado del pulso a la recopilación (>0 min),
        # el barrido previo (~0,8 min en los datos reales) y el plazo de publicación.
        # El cliente evalúa last_scene_utc, no generated_at_utc.
        def simulate(threshold, collection_delay, publish_delay):
            generated = at(collection_delay)
            pages_generated = generated
            scene_lag = 0.82
            peaks = []
            updates = 0
            with patch.dict(gate.KINDS, {"rayos": ("data/lightning.json", "generated_at_utc", threshold)}):
                for pulse in range(10, 48 * 60, 10):
                    now = at(pulse)
                    if not gate.decide("rayos", now, generated, pages_generated)[0]:
                        continue
                    # Sin solapamiento: en este escenario publica antes del siguiente pulso.
                    publish_at = at(pulse + publish_delay)
                    peak = (publish_at - pages_generated).total_seconds() / 60 + scene_lag
                    peaks.append(peak)
                    generated = pages_generated = at(pulse + collection_delay)
                    updates += 1
            return max(peaks), updates

        for collection_delay, publish_delay in ((0.75, 2), (0.75, 4), (4, 6)):
            with self.subTest(collection_delay=collection_delay, publish_delay=publish_delay):
                old_peak, old_updates = simulate(90, collection_delay, publish_delay)
                new_peak, new_updates = simulate(80, collection_delay, publish_delay)
                self.assertGreater(old_peak, 100)
                self.assertLessEqual(new_peak, 100)
                self.assertAlmostEqual(old_peak - new_peak, 10)
                self.assertGreater(new_updates, old_updates)
                self.assertLessEqual(new_updates, old_updates * 1.15 + 1)

    def test_new_threshold_when_clima_and_rayos_due_together(self):
        w = World(clima=-210, rayos=-80)
        w.pulse(0)
        self.assertEqual(w.active[0]["kind"], "clima")
        self.assertEqual(w.pending["kind"], "rayos")
        w.tick(3)
        self.assertEqual(w.active[0]["kind"], "rayos")
        w.tick(4)
        self.assertIsNone(w.active)
        self.assertEqual(w.pages, w.main)
        self.assertEqual(w.count("termina", "clima"), 1)
        self.assertEqual(w.count("termina", "rayos"), 1)
        w.pulse(10)
        self.assertIsNone(w.active, w.log)

    def test_revalidation_avoids_second_job_after_slow_collection(self):
        w = World(clima=-20, rayos=-80, obs=-1)
        with patch.dict(DURATION, {"rayos": 15}):
            w.pulse(0)
            w.pulse(10)
            self.assertEqual(w.pending["kind"], "rayos")
            w.tick(15)
        self.assertIsNone(w.active)
        self.assertEqual(w.count("inicia", "rayos"), 1)
        self.assertEqual(w.count("omitida", "rayos"), 1)
        self.assertEqual(w.count("termina", "rayos"), 1)

class DegradedTests(unittest.TestCase):
    def test_pulses_omitted_for_hours_recover_when_they_return(self):
        pulses = [m for m in jittered_pulses(1440, seed=5) if not (300 <= m < 540)]
        w = World(rayos=-30)
        run_world(w, 1440, pulses)
        # Sin pulsos 05:00–09:00 los datos envejecen; al volver se recupera en la
        # siguiente ventana (huecos de 120 min como máximo).
        first_after = min(m for m, e, k, o in w.log if e == "termina" and k == "rayos" and m >= 540)
        self.assertLessEqual(first_after - 540, gate.MAX_GAP + gate.WINDOW, w.log[-20:])

    def test_sparse_pulses_with_gaps_up_to_window_never_miss(self):
        pulses = jittered_pulses(2 * 1440, seed=11, period=15, jitter=4.9)
        w = World()
        worst = run_world(w, 2 * 1440, pulses)
        self.assertLessEqual(worst["rayos"], 80 + gate.WINDOW + 20 + 3, worst)

    def test_pages_unreachable_uses_main_only(self):
        w = World(pages_reachable=False)
        worst = run_world(w, 1440, jittered_pulses(1440, seed=2))
        self.assertLessEqual(worst["rayos"], 80 + gate.WINDOW + 14 + 3, worst)

    def test_corrupt_data_recovers_with_explicit_error(self):
        w = World(corrupt=("rayos",))
        self.assertEqual(gate.decide("rayos", at(30), None, None)[2], "error")
        run_world(w, 300, jittered_pulses(300, seed=4))
        self.assertIsNotNone(w.main["rayos"])
        first = min(m for m, e, k, o in w.log if e == "termina" and k == "rayos")
        self.assertLessEqual(first, gate.MAX_GAP + gate.WINDOW)

    def test_persistent_source_failure_backs_off(self):
        w = World(source_down=lambda kind, minute: kind == "rayos")
        run_world(w, 1440, jittered_pulses(1440, seed=9))
        attempts = w.count("inicia", "rayos", "pulso")
        self.assertGreater(attempts, 0)
        self.assertLessEqual(attempts, 2 * (1440 // gate.MAX_GAP + 4), "nunca cada 10 min")

    def test_corrupt_data_with_source_down_keeps_bounded_attempts(self):
        w = World(corrupt=("rayos",), source_down=lambda kind, minute: kind == "rayos")
        run_world(w, 1440, jittered_pulses(1440, seed=8))
        self.assertIsNone(w.main["rayos"])
        self.assertLessEqual(w.count("inicia", "rayos", "pulso"), 2 * 12 + 2)


def run_world_from(world, start, end, pulses):
    pulses = set(pulses)
    for minute in range(start, end):
        world.tick(minute)
        if minute in pulses:
            world.pulse(minute)


if __name__ == "__main__":
    unittest.main()
