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

    def __init__(self, level="no_detection_within_50km", km=None, degraded=None):
        self.level, self.km, self.degraded, self.seen = level, km, degraded, []

    def __call__(self, obs, now):
        self.seen.append(obs)
        degraded = (not obs["coverage_complete"]) if self.degraded is None else self.degraded
        return {"level": self.level, "closest_km": self.km, "degraded": degraded}


class Recorder:
    def __init__(self, fail_times=0):
        self.fail_times, self.sent = fail_times, []

    def __call__(self, message):
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("proveedor caído")
        self.sent.append(message["id"])


def run(state, policy, transport, now, fetch=lambda k: [], skip=(), autoack=True):
    """autoack: el dispositivo confirma todo lo entregado (pruebas de episodio)."""
    out = svc.step(state, scenes_until(now, skip=skip), fetch, policy, transport, now)
    if autoack:
        for m in state["outbox"]:
            if m["delivered"] and not m["acked"]:
                svc.ack(state, m["id"], now)
    return out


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
    def test_v2_observation_passes_every_timed_detection(self):
        st, now = svc.new_state(), T0 + dt.timedelta(minutes=10)
        old = now - dt.timedelta(minutes=5, seconds=1)
        fresh = now - dt.timedelta(minutes=1)
        svc.ingest(st, scenes_until(now), lambda k: [(old, 3.0), (fresh, 20.0)] if k == key_at(T0 + dt.timedelta(minutes=8)) else [], now)
        obs = svc.observe(st, now)
        self.assertTrue(obs["coverage_complete"])
        self.assertEqual(obs["coverage_end_utc"], svc.iso(now - svc.ALLOWANCE))
        # Sin recorte previo: la política del PR #11 filtra cada destello por edad.
        self.assertEqual(sorted(km for _, km in obs["detections"]), [3.0, 20.0])
        self.assertNotIn("observed_at_utc", obs)

    def test_missing_scene_is_a_gap(self):
        now = T0 + dt.timedelta(minutes=10)
        st = svc.new_state()
        svc.ingest(st, scenes_until(now, skip={now - dt.timedelta(minutes=3)}), lambda k: [], now)
        obs = svc.observe(st, now)
        self.assertFalse(obs["coverage_complete"])
        self.assertIsNone(obs["coverage_end_utc"])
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
        run(st, ScriptedPolicy("immediate", 4), tx, now, autoack=False)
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



class RegressionChatGPTAudit(unittest.TestCase):
    """Hallazgos de la auditoría de ChatGPT sobre 6e21355 (Issue #4)."""

    def test_unknown_interrupts_quiet_period(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("alert", 20), tx, T0 + dt.timedelta(minutes=10))
        for m in range(11, 21):
            run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=m))
        for m in range(21, 31):
            run(st, ScriptedPolicy("unknown"), tx, T0 + dt.timedelta(minutes=m))
        for m in range(31, 51):  # 19 min de cobertura completa tras el corte
            run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=m))
            if m < 51 - 1:
                self.assertFalse(any("closed" in x for x in tx.sent), f"cerró en min {m}")
        run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=51))
        self.assertTrue(any("closed" in x for x in tx.sent))

    def test_positive_with_partial_coverage_starts_degradation_watch(self):
        st, tx = svc.new_state(), Recorder()
        for m in range(10, 21):
            run(st, ScriptedPolicy("alert", 18, degraded=True), tx, T0 + dt.timedelta(minutes=m))
        kinds = [m["kind"] for m in st["outbox"]]
        self.assertEqual(kinds, ["level", "degraded"])

    def test_degraded_positive_never_counts_as_quiet(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("alert", 18), tx, T0 + dt.timedelta(minutes=10))
        for m in range(11, 60):
            run(st, ScriptedPolicy(degraded=True), tx, T0 + dt.timedelta(minutes=m))
        self.assertFalse(any(m["kind"] == "closed" for m in st["outbox"]))

    def test_accepted_without_ack_is_resent_with_same_id_then_stops(self):
        st, tx = svc.new_state(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        for s in range(0, 25):  # el riesgo persiste: cada ciclo lo vuelve a evaluar
            run(st, ScriptedPolicy("immediate", 4), tx, now + dt.timedelta(minutes=s), autoack=False)
        m = st["outbox"][0]
        self.assertEqual(tx.sent, [m["id"]] * (1 + svc.MAX_RESENDS))
        self.assertTrue(svc.ack(st, m["id"], now + dt.timedelta(minutes=26)))

    def test_ack_stops_resends(self):
        st, tx = svc.new_state(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("alert", 12), tx, now, autoack=False)
        svc.ack(st, st["outbox"][0]["id"], now + dt.timedelta(minutes=1))
        for s in range(2, 30):
            svc.deliver(st, tx, now + dt.timedelta(minutes=s))
        self.assertEqual(len(tx.sent), 1)

    def test_undelivered_alert_expires_instead_of_arriving_late(self):
        st, tx = svc.new_state(), Recorder(fail_times=10**6)
        now = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("alert", 12), tx, now)
        tx.fail_times = 0
        svc.deliver(st, tx, now + dt.timedelta(minutes=31))
        self.assertEqual(tx.sent, [])
        self.assertEqual(st["outbox"][0]["expired"], "too_old")

    def test_higher_level_supersedes_pending_lower(self):
        st, tx = svc.new_state(), Recorder(fail_times=10**6)
        run(st, ScriptedPolicy("prealert", 40), tx, T0 + dt.timedelta(minutes=10))
        run(st, ScriptedPolicy("immediate", 5), tx, T0 + dt.timedelta(minutes=11))
        tx.fail_times = 0
        svc.deliver(st, tx, T0 + dt.timedelta(minutes=20))
        self.assertEqual([x.split("-level-")[1] for x in tx.sent], ["immediate"])
        self.assertEqual(st["outbox"][0]["expired"], "superseded")

    def test_state_saved_atomically_and_reloaded(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("alert", 12), tx, T0 + dt.timedelta(minutes=10), autoack=False)
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "estado.json"
            svc.save_state(st, path)
            self.assertEqual(sorted(p.name for p in pathlib.Path(d).iterdir()), ["estado.json"])
            again = svc.load_state(path)
            svc.deliver(again, tx, T0 + dt.timedelta(minutes=11))
            self.assertEqual(len(tx.sent), 1, "lo ya aceptado no se reenvía antes del plazo de ack")
            self.assertEqual(svc.load_state(pathlib.Path(d) / "no").get("schema"), 1)

    def test_distance_precision_kept_until_policy(self):
        st, now = svc.new_state(), T0 + dt.timedelta(minutes=10)
        k = key_at(now - dt.timedelta(minutes=2))
        svc.ingest(st, scenes_until(now), lambda key: [(now - dt.timedelta(minutes=2), 50.004)] if key == k else [], now)
        self.assertEqual([km for _, km in svc.observe(st, now)["detections"]], [50.004])



class RegressionChatGPTAudit2(unittest.TestCase):
    """Segunda auditoría de ChatGPT sobre 68bf53d (Issue #4)."""

    def test_close_requires_real_continuity_not_two_evaluations(self):
        # Reproducción de ChatGPT: alert t0, quiet t0+1, quiet t0+40 sin evaluaciones ni escenas.
        st = svc.new_state()
        svc.decide(st, {"level": "alert", "closest_km": 20, "degraded": False}, T0)
        quiet = {"level": "no_detection_within_50km", "degraded": False}
        svc.decide(st, quiet, T0 + dt.timedelta(minutes=1))
        svc.decide(st, quiet, T0 + dt.timedelta(minutes=40))
        self.assertFalse(any(m["kind"] == "closed" for m in st["outbox"]))

    def test_evaluation_gap_restarts_quiet_period_even_with_scenes(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("alert", 20), tx, T0 + dt.timedelta(minutes=10))
        run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=11))
        for m in range(25, 45):  # 14 min sin evaluar; luego 19 min de calma
            run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=m))
        self.assertFalse(any(m["kind"] == "closed" for m in st["outbox"]))
        run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=45))
        self.assertTrue(any(m["kind"] == "closed" for m in st["outbox"]))

    def test_close_refused_if_stored_data_shows_gap_or_flash(self):
        st, tx = svc.new_state(), Recorder()
        hole = T0 + dt.timedelta(minutes=20)
        run(st, ScriptedPolicy("alert", 20), tx, T0 + dt.timedelta(minutes=10))
        for m in range(11, 40):
            run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=m), skip={hole})
        # El doble de prueba dice "calma" pero los datos guardados tienen un hueco.
        self.assertFalse(any(m["kind"] == "closed" for m in st["outbox"]))

    def test_expired_alert_reissued_while_danger_persists(self):
        # Reproducción de ChatGPT: inmediata t0, proveedor caído, recupera a t+31.
        st, tx = svc.new_state(), Recorder(fail_times=10**6)
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t)
        for m in range(1, 31):
            run(st, ScriptedPolicy("immediate", 4), tx, t + dt.timedelta(minutes=m))
        tx.fail_times = 0
        run(st, ScriptedPolicy("immediate", 4), tx, t + dt.timedelta(minutes=31))
        run(st, ScriptedPolicy("immediate", 4), tx, t + dt.timedelta(minutes=32))
        self.assertEqual(st["outbox"][0]["expired"], "too_old")
        self.assertEqual(len(tx.sent), 1)
        self.assertTrue(tx.sent[0].startswith(svc.iso(t + dt.timedelta(minutes=31))))
        self.assertIn("immediate", tx.sent[0])

    def test_expired_alert_not_reissued_after_danger_ends(self):
        st, tx = svc.new_state(), Recorder(fail_times=10**6)
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t)
        for m in range(1, 40):
            run(st, ScriptedPolicy("unknown"), tx, t + dt.timedelta(minutes=m))
        tx.fail_times = 0
        run(st, ScriptedPolicy("unknown"), tx, t + dt.timedelta(minutes=40))
        self.assertFalse(any("level" in x for x in tx.sent))

    def test_new_episode_supersedes_pending_old_close(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("alert", 20), tx, T0 + dt.timedelta(minutes=10))
        tx.fail_times = 10**6
        for m in range(11, 32):
            run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=m))
        closed = next(m for m in st["outbox"] if m["kind"] == "closed")
        run(st, ScriptedPolicy("prealert", 45), tx, T0 + dt.timedelta(minutes=33))
        tx.fail_times = 0
        svc.deliver(st, tx, T0 + dt.timedelta(minutes=40))
        self.assertEqual(closed["expired"], "superseded")
        self.assertFalse(any("closed" in x for x in tx.sent))
        self.assertTrue(any("prealert" in x for x in tx.sent))



class RegressionChatGPTAudit3(unittest.TestCase):
    """Tercera auditoría de ChatGPT sobre c63492d (Issue #4)."""

    def test_old_accepted_prealert_never_resent_after_immediate(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("prealert", 40), tx, t, autoack=False)
        run(st, ScriptedPolicy("immediate", 5), tx, t + dt.timedelta(minutes=1), autoack=False)
        for m in range(2, 20):
            run(st, ScriptedPolicy("immediate", 5), tx, t + dt.timedelta(minutes=m), autoack=False)
        first_immediate = next(i for i, x in enumerate(tx.sent) if "immediate" in x)
        self.assertFalse(any("prealert" in x for x in tx.sent[first_immediate:]))
        self.assertEqual(st["outbox"][0]["expired"], "superseded")

    def test_accepted_unacked_message_not_resent_after_ttl_when_process_was_down(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("alert", 20), tx, t, autoack=False)
        svc.deliver(st, tx, t + dt.timedelta(minutes=40))  # el proceso no corrió en 40 min
        self.assertEqual(tx.sent, [st["outbox"][0]["id"]])
        self.assertEqual(st["outbox"][0]["expired"], "too_old")

    def test_after_downtime_persisting_danger_gets_fresh_message(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("alert", 20), tx, t, autoack=False)
        later = t + dt.timedelta(minutes=40)
        run(st, ScriptedPolicy("alert", 12), tx, later, autoack=False)
        self.assertEqual(len(tx.sent), 2)
        self.assertTrue(tx.sent[1].startswith(svc.iso(later)))
        self.assertIn("12 km", st["outbox"][-1]["text"])

    def test_pending_degraded_notice_dropped_after_recovery(self):
        st, tx = svc.new_state(), Recorder(fail_times=10**6)
        for m in range(10, 21):
            run(st, ScriptedPolicy("unknown"), tx, T0 + dt.timedelta(minutes=m))
        deg = next(m for m in st["outbox"] if m["kind"] == "degraded")
        run(st, ScriptedPolicy(), tx, T0 + dt.timedelta(minutes=21))  # cobertura recuperada
        tx.fail_times = 0
        svc.deliver(st, tx, T0 + dt.timedelta(minutes=30))
        self.assertEqual(tx.sent, [])
        self.assertEqual(deg["expired"], "recovered")

    def test_acceptance_history_kept_separate_from_retry_state(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        for m in range(0, 12):
            run(st, ScriptedPolicy("immediate", 4), tx, t + dt.timedelta(minutes=m), autoack=False)
        m = st["outbox"][0]
        self.assertEqual(len(m["accepted"]), 1 + svc.MAX_RESENDS)
        self.assertEqual(m["delivered"], m["accepted"][0])
        self.assertFalse(m["pending_send"])



class SecondIncidentRegression(unittest.TestCase):
    """Incidente 20-dic: inmediata, se aleja a prealerta y vuelve a <=10 km en el mismo episodio."""

    def levels_sent(self, plan):
        st, tx = svc.new_state(), Recorder()
        for m, (lvl, km) in plan:
            run(st, ScriptedPolicy(lvl, km), tx, T0 + dt.timedelta(minutes=m))
        return [x.split("-level-")[1] for x in tx.sent if "-level-" in x]

    def test_return_after_sustained_lower_level_is_notified_again(self):
        plan = [(m, ("immediate", 3)) for m in range(10, 20)]
        plan += [(m, ("prealert", 30)) for m in range(20, 40)]
        plan += [(m, ("immediate", 0.2)) for m in range(40, 45)]
        self.assertEqual(self.levels_sent(plan), ["immediate", "immediate"])

    def test_brief_dip_does_not_renotify(self):
        plan = [(m, ("immediate", 3)) for m in range(10, 20)]
        plan += [(m, ("prealert", 30)) for m in range(20, 30)]  # solo 10 min
        plan += [(m, ("immediate", 2)) for m in range(30, 35)]
        self.assertEqual(self.levels_sent(plan), ["immediate"])

    def test_rise_to_intermediate_after_dip_notifies_that_level(self):
        plan = [(m, ("immediate", 3)) for m in range(10, 20)]
        plan += [(m, ("prealert", 30)) for m in range(20, 40)]
        plan += [(m, ("alert", 18)) for m in range(40, 45)]
        self.assertEqual(self.levels_sent(plan), ["immediate", "alert"])



class RegressionChatGPTAudit4(unittest.TestCase):
    """Cuarta auditoría de ChatGPT sobre 6f97d04 (Issue #4)."""

    def test_unknown_interrupts_descent(self):
        # Reproducción: inmediata t0, alerta t+1, unknown t+2..t+19, alerta t+20.
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("immediate", 4), tx, T0 + dt.timedelta(minutes=10))
        run(st, ScriptedPolicy("alert", 20), tx, T0 + dt.timedelta(minutes=11))
        for m in range(12, 30):
            run(st, ScriptedPolicy("unknown"), tx, T0 + dt.timedelta(minutes=m))
        run(st, ScriptedPolicy("alert", 20), tx, T0 + dt.timedelta(minutes=30))
        self.assertEqual(st["episode"]["notified_rank"], 3)
        self.assertFalse(any(e["event"] == "deescalated" for e in st["log"]))

    def test_degraded_coverage_interrupts_descent(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("immediate", 4), tx, T0 + dt.timedelta(minutes=10))
        for m in range(11, 30):
            run(st, ScriptedPolicy("prealert", 40, degraded=(m % 5 == 0)), tx, T0 + dt.timedelta(minutes=m))
        self.assertFalse(any(e["event"] == "deescalated" for e in st["log"]))

    def test_evaluation_gap_interrupts_descent(self):
        st, tx = svc.new_state(), Recorder()
        run(st, ScriptedPolicy("immediate", 4), tx, T0 + dt.timedelta(minutes=10))
        for m in list(range(11, 15)) + list(range(25, 36)):
            run(st, ScriptedPolicy("prealert", 40), tx, T0 + dt.timedelta(minutes=m))
        self.assertFalse(any(e["event"] == "deescalated" for e in st["log"]))

    def test_resend_requires_current_risk(self):
        # Reproducción: inmediata sin ack t0, calma t+6 con el episodio abierto.
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t, autoack=False)
        run(st, ScriptedPolicy(), tx, t + dt.timedelta(minutes=6), autoack=False)
        self.assertEqual(len(tx.sent), 1)
        # Desde la quinta auditoría: no se anula (sigue cubriendo el peligro), se pospone.
        self.assertIsNone(st["outbox"][0]["expired"])

    def test_resend_without_recent_evidence_is_dropped(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t, autoack=False)
        svc.deliver(st, tx, t + dt.timedelta(minutes=6))  # sin evaluar: evidencia de hace 6 min
        self.assertEqual(len(tx.sent), 1)

    def test_resend_is_reformulated_with_current_distance(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t, autoack=False)
        for m in range(1, 6):
            run(st, ScriptedPolicy("immediate", 1.2), tx, t + dt.timedelta(minutes=m), autoack=False)
        m = st["outbox"][0]
        self.assertEqual(len(tx.sent), 2)
        self.assertTrue(m["text"].startswith("Recordatorio:"))
        self.assertIn("1 km", m["text"])
        self.assertIn(svc._hhmm(t + dt.timedelta(minutes=5)), m["text"])

    def test_pending_higher_alert_dropped_when_current_risk_lower(self):
        st, tx = svc.new_state(), Recorder(fail_times=10**6)
        run(st, ScriptedPolicy("immediate", 4), tx, T0 + dt.timedelta(minutes=10))
        for m in range(11, 27):
            run(st, ScriptedPolicy("prealert", 40), tx, T0 + dt.timedelta(minutes=m))
        tx.fail_times = 0
        run(st, ScriptedPolicy("prealert", 40), tx, T0 + dt.timedelta(minutes=27))
        self.assertFalse(any("immediate" in x for x in tx.sent))
        self.assertIn(st["outbox"][0]["expired"], ("risk_dropped", "superseded"))

    def test_pending_alert_still_sent_without_data_and_carries_detection_time(self):
        st, tx = svc.new_state(), Recorder(fail_times=2)
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t)
        for m in range(1, 4):
            run(st, ScriptedPolicy("unknown"), tx, t + dt.timedelta(minutes=m))
        self.assertEqual(len(tx.sent), 1)
        self.assertIn(svc._hhmm(t), st["outbox"][0]["text"])

    def test_automatic_receipt_is_not_ack(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t, autoack=False)
        mid = st["outbox"][0]["id"]
        self.assertTrue(svc.receipt(st, mid, t + dt.timedelta(seconds=5)))
        for m in range(1, 6):
            run(st, ScriptedPolicy("immediate", 4), tx, t + dt.timedelta(minutes=m), autoack=False)
        self.assertEqual(len(tx.sent), 2, "la recepción automática no detiene el recordatorio")
        self.assertIsNone(st["outbox"][0]["acked"])

    def test_repeated_invocation_same_minute_sends_once(self):
        store, tx = svc.MemoryStore(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        args = (scenes_until(now), lambda k: [], ScriptedPolicy("alert", 12), tx, now)
        self.assertEqual(svc.run_cycle(store, *args), "ok")
        self.assertEqual(svc.run_cycle(store, *args), "duplicate")
        self.assertEqual(len(tx.sent), 1)

    def test_concurrent_invocation_aborts_before_sending(self):
        store, tx = svc.MemoryStore(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        stale_state, stale_version = store.load()
        svc.run_cycle(store, scenes_until(now), lambda k: [], ScriptedPolicy("alert", 12), tx, now)
        # Segunda invocación que leyó antes: su primer guardado choca y no envía.
        svc.evaluate_cycle(stale_state, scenes_until(now), lambda k: [], ScriptedPolicy("immediate", 3), now)
        with self.assertRaises(svc.Conflict):
            store.save(stale_state, stale_version)
        self.assertEqual(len(tx.sent), 1)



class Crash(BaseException):
    """Caída dura del proceso (no la captura el manejo de errores normal)."""


class RegressionChatGPTAudit5(unittest.TestCase):
    """Quinta auditoría de ChatGPT sobre cfff3c5 (Issue #4)."""

    def test_returning_danger_after_risk_dropped_is_notified(self):
        # Reproducción: inmediata t0 con proveedor caído, alerta t+1 (risk_dropped),
        # inmediata t+2..t+45 con el transporte recuperado.
        st, tx = svc.new_state(), Recorder(fail_times=10**6)
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t)
        run(st, ScriptedPolicy("alert", 20), tx, t + dt.timedelta(minutes=1))
        self.assertEqual(st["outbox"][0]["expired"], "risk_dropped")
        tx.fail_times = 0
        for m in range(2, 46):
            run(st, ScriptedPolicy("immediate", 4), tx, t + dt.timedelta(minutes=m))
        self.assertEqual([x.split("-level-")[1] for x in tx.sent], ["immediate"])
        self.assertTrue(tx.sent[0].startswith(svc.iso(t + dt.timedelta(minutes=2))))

    def test_accepted_unacked_alert_survives_dip_and_reminds_when_danger_returns(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        run(st, ScriptedPolicy("immediate", 4), tx, t, autoack=False)
        run(st, ScriptedPolicy("alert", 20), tx, t + dt.timedelta(minutes=1), autoack=False)
        for m in range(2, 46):
            run(st, ScriptedPolicy("immediate", 4), tx, t + dt.timedelta(minutes=m), autoack=False)
        self.assertNotEqual(st["outbox"][0]["expired"], "no_current_risk", "la baja breve no lo anula")
        after_dip = tx.sent[1:]
        self.assertGreaterEqual(len(after_dip), 2, "recordatorios y aviso fresco tras 30 min")
        self.assertLessEqual(len(after_dip), 5, "sin ráfaga de avisos")

    def test_flapping_risk_does_not_storm(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        for m in range(0, 30):
            lvl = ("immediate", 4) if m % 2 == 0 else ("alert", 20)
            run(st, ScriptedPolicy(*lvl), tx, t + dt.timedelta(minutes=m), autoack=False)
        self.assertLessEqual(len(tx.sent), 1 + svc.MAX_RESENDS)

    def test_flapping_with_ack_sends_once(self):
        st, tx = svc.new_state(), Recorder()
        t = T0 + dt.timedelta(minutes=10)
        for m in range(0, 30):
            lvl = ("immediate", 4) if m % 2 == 0 else ("alert", 20)
            run(st, ScriptedPolicy(*lvl), tx, t + dt.timedelta(minutes=m))
        self.assertEqual(len(tx.sent), 1)

    def test_next_minute_cannot_interleave_while_lease_held(self):
        store, tx = svc.MemoryStore(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        self.assertTrue(store.acquire("ejecucion-lenta", now, svc.LEASE_TTL))
        later = now + dt.timedelta(seconds=40)
        res = svc.run_cycle(store, scenes_until(later), lambda k: [], ScriptedPolicy("immediate", 3), tx, later)
        self.assertEqual(res, "busy")
        self.assertEqual(tx.sent, [])

    def test_same_minute_duplicate_invocations_are_mutually_excluded(self):
        store, tx = svc.MemoryStore(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        order = []

        def slow_transport(message):
            # Mientras la primera invocación envía, llega una duplicada del mismo minuto.
            order.append(svc.run_cycle(store, scenes_until(now), lambda k: [],
                                       ScriptedPolicy("alert", 12), Recorder(), now))
            tx(message)
        svc.run_cycle(store, scenes_until(now), lambda k: [], ScriptedPolicy("alert", 12), slow_transport, now)
        self.assertEqual(order, ["busy"])
        self.assertEqual(len(tx.sent), 1)

    def test_crash_after_first_cas_resumes_after_lease_with_same_id(self):
        store, tx = svc.MemoryStore(), Recorder()
        now = T0 + dt.timedelta(minutes=10)

        def crashing(message):
            tx(message)  # el proveedor aceptó...
            raise Crash()  # ...y el proceso murió antes del segundo guardado
        with self.assertRaises(Crash):
            svc.run_cycle(store, scenes_until(now), lambda k: [], ScriptedPolicy("alert", 12), crashing, now)
        soon = now + dt.timedelta(seconds=30)
        self.assertEqual(svc.run_cycle(store, scenes_until(soon), lambda k: [],
                                       ScriptedPolicy("alert", 12), tx, soon, cycle_id="x1"), "busy")
        later = now + dt.timedelta(seconds=60)
        self.assertEqual(svc.run_cycle(store, scenes_until(later), lambda k: [],
                                       ScriptedPolicy("alert", 12), tx, later), "ok")
        self.assertEqual(len(tx.sent), 2)
        self.assertEqual(tx.sent[0], tx.sent[1], "repetición con el mismo id: deduplicable")



class LeaseDeadlineAndFencing(unittest.TestCase):
    """Sexta revisión de ChatGPT sobre b7b6c96: el lease vence aunque el dueño siga vivo."""

    def test_slow_evaluation_past_deadline_sends_nothing(self):
        store, tx = svc.MemoryStore(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        late = lambda: now + dt.timedelta(seconds=50)
        res = svc.run_cycle(store, scenes_until(now), lambda k: [], ScriptedPolicy("alert", 12), tx, now, clock=late)
        self.assertEqual(res, "deadline")
        self.assertEqual(tx.sent, [])
        self.assertEqual(store.load()[1], 0, "no guardó nada")

    def test_deadline_stops_sending_midway_and_next_cycle_recovers(self):
        st, tx = svc.new_state(), Recorder()
        now = T0 + dt.timedelta(minutes=10)
        svc.evaluate_cycle(st, scenes_until(now), lambda k: [], ScriptedPolicy("alert", 12), now)
        svc.deliver(st, tx, now, deadline=now + svc.CYCLE_DEADLINE, clock=lambda: now + dt.timedelta(seconds=46))
        self.assertEqual(tx.sent, [])
        self.assertTrue(st["outbox"][0]["pending_send"])
        nxt = now + dt.timedelta(minutes=1)
        run(st, ScriptedPolicy("alert", 12), tx, nxt)
        self.assertEqual(len(tx.sent), 1)

    def test_owner_with_expired_lease_cannot_save(self):
        store = svc.MemoryStore()
        now = T0 + dt.timedelta(minutes=10)
        self.assertTrue(store.acquire("A", now, svc.LEASE_TTL))
        state, version = store.load()
        after = now + dt.timedelta(seconds=56)
        self.assertTrue(store.acquire("B", after, svc.LEASE_TTL))  # A sigue vivo pero venció
        with self.assertRaises(svc.Conflict):
            store.save(state, version, "A", after)

    def test_deadline_below_lease_ttl(self):
        self.assertLess(svc.CYCLE_DEADLINE, svc.LEASE_TTL)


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
