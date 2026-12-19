"""Pruebas sandbox del prototipo de alerta GLM. Sin red, sin secretos, sin envíos.

La política 50/25/10 km vive en el PR #11; aquí se usa un doble de prueba que
devuelve niveles prefijados, y una prueba E2E opcional con la política real si
scripts/lightning_alert_policy.py está presente (rama del PR #11).
"""
import datetime as dt
import importlib.util
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import glm_alert_service as svc  # noqa: E402
from glm_incident_replay import find_gaps, scene_bounds, select_scenes  # noqa: E402

UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 19, 20, 0, tzinfo=UTC)


def key_at(start):
    end = start + dt.timedelta(seconds=20)
    f = lambda t: t.strftime("%Y%j%H%M%S") + "0"
    return f"GLM-L2-LCFA/x/OR_GLM-L2-LCFA_G19_s{f(start)}_e{f(end)}_c{f(end)}.nc"


def scenes_until(now, since=T0 - dt.timedelta(minutes=10), latency=11, skip=()):
    """Escenas de 20 s visibles en `now` (LastModified = fin + latency)."""
    out, t = [], since
    while t + dt.timedelta(seconds=20 + latency) <= now:
        if t not in skip:
            out.append((key_at(t), t + dt.timedelta(seconds=20 + latency)))
        t += dt.timedelta(seconds=20)
    return out


class ScriptedPolicy:
    """Doble de prueba: registra observaciones y devuelve el nivel indicado."""

    def __init__(self, level="no_detection_within_50km", km=None):
        self.level, self.km, self.seen = level, km, []

    def __call__(self, obs, now):
        self.seen.append(obs)
        return {"level": self.level, "closest_km": self.km, "degraded": not obs["coverage_complete"]}


class Recorder:
    def __init__(self, fail_times=0):
        self.fail_times, self.sent = fail_times, []

    def __call__(self, message):
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("proveedor caído")
        self.sent.append(message["id"])


def run(state, policy, transport, now, fetch=lambda k: [], skip=()):
    return svc.step(state, scenes_until(now, skip=skip), fetch, policy, transport, now)


class ReplayHelpers(unittest.TestCase):
    def test_scene_bounds_tenths(self):
        s, e = scene_bounds(key_at(T0))
        self.assertEqual((s, e - s), (T0, dt.timedelta(seconds=20)))

    def test_select_dedups_same_start_keeps_first_available(self):
        k = key_at(T0)
        late = k.replace("_c", "_c9")  # misma escena reprocesada
        items = [(late, T0 + dt.timedelta(minutes=5), 1), (k, T0 + dt.timedelta(seconds=31), 1)]
        got = select_scenes(items, T0, T0 + dt.timedelta(minutes=1))
        self.assertEqual([g["key"] for g in got], [k])

    def test_gaps(self):
        sc = [{"start": T0, "end": T0 + dt.timedelta(seconds=20)},
              {"start": T0 + dt.timedelta(seconds=40), "end": T0 + dt.timedelta(seconds=60)}]
        gaps = find_gaps(sc, T0, T0 + dt.timedelta(seconds=80))
        self.assertEqual([(a - T0).seconds for a, _ in gaps], [20, 60])


class ObserveTests(unittest.TestCase):
    def test_complete_coverage_and_window_starts_at_policy_max_age(self):
        st, now = svc.new_state(), T0 + dt.timedelta(minutes=10)
        old = now - dt.timedelta(minutes=5, seconds=1)
        fresh = now - dt.timedelta(minutes=1)
        svc.ingest(st, scenes_until(now), lambda k: [(old, 3.0), (fresh, 20.0)] if k == key_at(T0 + dt.timedelta(minutes=8)) else [], now)
        obs = svc.observe(st, now)
        self.assertTrue(obs["coverage_complete"])
        self.assertEqual(obs["distances_km"], [20.0])  # el destello de 5:01 queda fuera
        self.assertEqual(obs["observed_at_utc"], svc.iso(fresh))

    def test_missing_scene_is_a_gap(self):
        now = T0 + dt.timedelta(minutes=10)
        st = svc.new_state()
        svc.ingest(st, scenes_until(now, skip={now - dt.timedelta(minutes=3)}), lambda k: [], now)
        obs = svc.observe(st, now)
        self.assertFalse(obs["coverage_complete"])
        self.assertEqual(len(obs["gaps"]), 1)

    def test_provider_delay_beyond_allowance_is_incomplete(self):
        now = T0 + dt.timedelta(minutes=10)
        st = svc.new_state()
        svc.ingest(st, scenes_until(now - dt.timedelta(minutes=3)), lambda k: [], now)
        self.assertFalse(svc.observe(st, now)["coverage_complete"])

    def test_no_scenes_means_unknown_without_calling_policy(self):
        st, pol = svc.new_state(), ScriptedPolicy()
        _, result = svc.step(st, [], lambda k: [], pol, Recorder(), T0)
        self.assertEqual(result["level"], "unknown")
        self.assertEqual(pol.seen, [])


class IngestTests(unittest.TestCase):
    def test_unreadable_scene_retried_then_counted_as_gap(self):
        st = svc.new_state()
        bad = key_at(T0 + dt.timedelta(minutes=7))
        calls = []

        def fetch(k):
            calls.append(k)
            if k == bad:
                raise OSError("timeout")
            return []
        for m in range(10, 16):
            svc.ingest(st, scenes_until(T0 + dt.timedelta(minutes=m)), fetch, T0 + dt.timedelta(minutes=m))
        self.assertEqual(calls.count(bad), svc.MAX_SCENE_ATTEMPTS)
        self.assertFalse(st["scenes"][bad]["readable"])
        self.assertEqual(sum(e["event"] == "scene_error" for e in st["log"]), 3)

    def test_each_scene_fetched_once(self):
        st, calls = svc.new_state(), []
        for m in (10, 11, 12):
            now = T0 + dt.timedelta(minutes=m)
            svc.ingest(st, scenes_until(now), lambda k: calls.append(k) or [], now)
        self.assertEqual(len(calls), len(set(calls)))

    def test_old_flashes_pruned(self):
        st = svc.new_state()
        now = T0 + dt.timedelta(minutes=10)
        svc.ingest(st, scenes_until(now), lambda k: [(now - dt.timedelta(minutes=9), 40.0)], now)
        later = now + dt.timedelta(minutes=61)
        svc.ingest(st, [], lambda k: [], later)
        self.assertEqual(st["flashes"], [])


class EpisodeAndDeliveryTests(unittest.TestCase):
    def test_escalates_once_per_level_and_never_downgrades_noisily(self):
        st, tx = svc.new_state(), Recorder()
        seq = [("prealert", 40), ("prealert", 38), ("alert", 20), ("prealert", 30), ("immediate", 6), ("alert", 15)]
        for i, (lvl, km) in enumerate(seq):
            run(st, ScriptedPolicy(lvl, km), tx, T0 + dt.timedelta(minutes=10 + i))
        self.assertEqual([m.split("-level-")[1] for m in tx.sent], ["prealert", "alert", "immediate"])

    def test_degraded_after_ten_minutes_of_unknown_not_before(self):
        st, tx = svc.new_state(), Recorder()
        for m in range(0, 10):
            run(st, ScriptedPolicy("unknown"), tx, T0 + dt.timedelta(minutes=10 + m))
        self.assertEqual(tx.sent, [])
        run(st, ScriptedPolicy("unknown"), tx, T0 + dt.timedelta(minutes=20))
        self.assertEqual(len(tx.sent), 1)
        self.assertIn("degraded", tx.sent[0])
        for m in range(21, 40):
            run(st, ScriptedPolicy("unknown"), tx, T0 + dt.timedelta(minutes=m))
        self.assertEqual(len(tx.sent), 1, "sin repetir el aviso de degradación")

    def test_close_requires_twenty_quiet_minutes_and_unknown_resets_nothing_to_clear(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("alert", 20), tx, T0 + dt.timedelta(minutes=10))
        for m in range(11, 30):
            run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=m))
        self.assertFalse(any("closed" in s for s in tx.sent))
        run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=31))
        self.assertTrue(any("closed" in s for s in tx.sent))
        msg = next(m for m in st["outbox"] if m["kind"] == "closed")
        self.assertIn("No es un cese oficial", msg["text"])

    def test_zero_without_episode_sends_nothing(self):
        st, tx = svc.new_state(), Recorder()
        for m in range(10, 60):
            run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=m))
        self.assertEqual(tx.sent, [])

    def test_delivery_retries_with_backoff_then_ack(self):
        st, tx = svc.new_state(), Recorder(fail_times=2)
        now = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, now)
        m = st["outbox"][0]
        self.assertEqual((m["attempts"], m["delivered"]), (1, None))
        svc.deliver(st, tx, now + dt.timedelta(seconds=10))
        self.assertEqual(m["attempts"], 1, "respeta el backoff")
        svc.deliver(st, tx, now + dt.timedelta(seconds=30))
        svc.deliver(st, tx, now + dt.timedelta(seconds=90))
        self.assertEqual(m["attempts"], 3)
        self.assertIsNotNone(m["delivered"])
        self.assertIsNone(m["acked"], "entregado al proveedor no es confirmado por el dispositivo")
        self.assertTrue(svc.ack(st, m["id"], now + dt.timedelta(seconds=95)))
        self.assertFalse(svc.ack(st, m["id"], now + dt.timedelta(seconds=96)))
        self.assertEqual(len(m["errors"]), 2)

    def test_file_transport_is_local_only(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "outbox.jsonl"
            st = svc.new_state()
            run(st, ScriptedPolicy("alert", 12), svc.FileTransport(path), T0 + dt.timedelta(minutes=10))
            self.assertIn("ALERTA", path.read_text())


POLICY = ROOT / "scripts" / "lightning_alert_policy.py"


@unittest.skipUnless(POLICY.exists(), "política del PR #11 no presente en esta rama")
class EndToEndWithPR11Policy(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("lightning_alert_policy", POLICY)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.policy = mod.evaluate

    def test_storm_approach_sandbox(self):
        st, tx = svc.new_state(), Recorder()
        # Destellos sintéticos que se acercan: 45 km (min 12), 20 km (min 30), 6 km (min 45).
        plan = {12: 45.0, 30: 20.0, 45: 6.0}

        def fetch(k):
            s, _ = scene_bounds(k)
            minute = int((s - T0).total_seconds() // 60)
            return [(s + dt.timedelta(seconds=5), plan[minute])] if minute in plan and s.second == 0 else []
        times = {}
        for m in range(5, 60):
            now = T0 + dt.timedelta(minutes=m)
            run(st, self.policy, tx, now, fetch)
            for sid in tx.sent:
                times.setdefault(sid.split("-level-")[-1], m)
        self.assertEqual(times, {"prealert": 13, "alert": 31, "immediate": 46})
