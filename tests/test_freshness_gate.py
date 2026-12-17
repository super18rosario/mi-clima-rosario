"""Compuerta de frescura para clima/rayos: reglas unitarias (sin red)."""
import datetime as dt
import io
import itertools
import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import freshness_gate as gate

NOW = dt.datetime(2026, 12, 13, 15, 0, tzinfo=dt.timezone.utc)
FRESH_OBS = NOW - dt.timedelta(hours=2)   # observación diaria ya hecha hoy (06:23 < 13:00)


def ago(minutes):
    return NOW - dt.timedelta(minutes=minutes)


class WindowTests(unittest.TestCase):
    def test_offsets_double_up_to_two_hours(self):
        offsets = list(itertools.islice(gate.attempt_offsets(), 40))
        self.assertEqual(offsets[:6], [0, 30, 90, 210, 330, 450])
        gaps = [b - a for a, b in zip(offsets, offsets[1:])]
        self.assertTrue(all(30 <= g <= 120 for g in gaps))
        self.assertGreater(min(gaps), gate.WINDOW, "las ventanas no se solapan")

    def test_any_pulse_gap_up_to_window_never_misses_a_window(self):
        # Pulsos separados por G <= WINDOW minutos con cualquier desfase.
        for threshold in (0, 20, 80, 90, 210):
            for start in [threshold + o for o in list(itertools.islice(gate.attempt_offsets(), 8))]:
                for gap in (5, 10, 13, 17, 19.9):
                    for phase in range(0, 20):
                        pulses = [start - phase + gap * k for k in range(0, 10)]
                        self.assertTrue(
                            any(start <= p < start + gate.WINDOW and gate.in_attempt_window(p, threshold)
                                for p in pulses), (threshold, start, gap, phase))

    def test_regular_pulse_admits_at_most_two_per_window(self):
        for phase in range(10):
            ages = [80 + phase + 10 * k for k in range(-2, 300)]
            for start in [80 + o for o in list(itertools.islice(gate.attempt_offsets(), 10))]:
                inside = [a for a in ages if start <= a < start + gate.WINDOW]
                self.assertIn(len(inside), (1, 2))

    def test_modular_windows_match_offsets_and_have_no_horizon(self):
        offsets = list(itertools.islice(gate.attempt_offsets(), 400))
        for rel in range(0, offsets[-1]):
            expected = any(o <= rel < o + gate.WINDOW for o in offsets)
            self.assertEqual(gate.in_attempt_window(80 + rel, 80), expected, rel)
        # Contraejemplo de ChatGPT: datos válidos de 31 y 60 días (y 1 año).
        for days in (31, 60, 365):
            start = days * 1440
            hits = [m for m in range(start, start + gate.MAX_GAP) if gate.in_attempt_window(m, 80)]
            self.assertEqual(len(hits), gate.WINDOW, days)
            self.assertTrue(gate.decide("rayos", NOW, ago(start + (hits[0] - start)), None)[0], days)

    def test_very_old_data_retries_at_most_every_two_hours(self):
        # Caso real del 13-dic: rayos con ~13 h de antigüedad.
        for start in range(700, 900):
            ages = range(start, start + 125, 10)
            self.assertTrue(any(gate.in_attempt_window(a, 80) for a in ages), start)

    def test_recovery_window_every_two_hours(self):
        hits = [m for m in range(24 * 60)
                if gate.in_recovery_window(NOW.replace(hour=m // 60, minute=m % 60))]
        self.assertEqual(len(hits), 12 * gate.WINDOW)
        self.assertEqual(hits[0], 0)
        self.assertEqual(hits[gate.WINDOW], 120)


class DailyObservationTests(unittest.TestCase):
    def test_due_is_last_0623_utc(self):
        before = NOW.replace(hour=5)
        self.assertEqual(gate.last_daily_due(before), (before - dt.timedelta(days=1)).replace(hour=6, minute=23))
        self.assertEqual(gate.last_daily_due(NOW), NOW.replace(hour=6, minute=23))

    def test_future_observation_is_not_done(self):
        self.assertTrue(gate.observation_pending(NOW, NOW + dt.timedelta(days=3)))
        self.assertTrue(gate.observation_pending(NOW, NOW + dt.timedelta(minutes=6)))
        self.assertFalse(gate.observation_pending(NOW, NOW + dt.timedelta(minutes=4)))

    def test_pending_rules(self):
        self.assertTrue(gate.observation_pending(NOW, None))
        # Caso real del 13-dic: última observación 12-dic 22:27, cron de 06:23 no corrió.
        self.assertTrue(gate.observation_pending(NOW, dt.datetime(2026, 12, 12, 22, 27, tzinfo=dt.timezone.utc)))
        self.assertFalse(gate.observation_pending(NOW, NOW.replace(hour=6, minute=40)))
        self.assertFalse(gate.observation_pending(NOW.replace(hour=5), NOW.replace(hour=1)))


class DecideTests(unittest.TestCase):
    def d(self, kind, main, pages=None, obs=FRESH_OBS, now=NOW):
        return gate.decide(kind, now, main, pages, obs)[0]

    def test_fresh_data_does_not_run(self):
        self.assertFalse(self.d("rayos", ago(30), ago(30)))
        self.assertFalse(self.d("clima", ago(200), ago(200)))

    def test_stale_main_runs_in_windows_only(self):
        self.assertFalse(self.d("rayos", ago(79.99)))
        self.assertTrue(self.d("rayos", ago(80)))
        self.assertTrue(self.d("rayos", ago(99.99)))
        self.assertFalse(self.d("rayos", ago(100)))      # entre ventanas
        self.assertTrue(self.d("rayos", ago(110)))       # 80 + 30
        self.assertFalse(self.d("rayos", ago(140)))
        self.assertTrue(self.d("rayos", ago(170)))       # 80 + 90
        self.assertTrue(self.d("clima", ago(210)))
        self.assertFalse(self.d("clima", ago(230)))

    def test_new_threshold_does_not_change_lag_or_clima(self):
        self.assertEqual(gate.KINDS["rayos"][2], 80)
        self.assertEqual(gate.KINDS["clima"][2], 210)
        self.assertEqual(gate.PAGES_LAG, 20)
        self.assertEqual(gate.WINDOW, 20)
        # Publicación deliberadamente omitida: seguimos respetando PAGES_LAG.
        self.assertFalse(self.d("rayos", ago(10), ago(100)))
        self.assertTrue(self.d("rayos", ago(20), ago(110)))
        self.assertFalse(self.d("rayos", ago(40), ago(130)))

    def test_publication_lag_triggers_republish_in_windows(self):
        main = ago(25)
        self.assertTrue(self.d("rayos", main, main - dt.timedelta(minutes=60)))
        self.assertFalse(self.d("rayos", ago(45), ago(95)))
        self.assertFalse(self.d("rayos", main, main - dt.timedelta(minutes=10)))

    def test_pages_unreachable_evaluates_main_only(self):
        self.assertTrue(self.d("rayos", ago(95), None))
        self.assertFalse(self.d("rayos", ago(30), None))

    def test_missing_corrupt_or_future_data_is_error_with_periodic_recovery(self):
        for bad in (None, NOW + dt.timedelta(minutes=30)):
            in_win = gate.decide("rayos", NOW.replace(hour=14, minute=5), bad, None)
            out_win = gate.decide("rayos", NOW.replace(hour=14, minute=45), bad, None)
            self.assertEqual((in_win[0], in_win[2]), (True, "error"))
            self.assertEqual((out_win[0], out_win[2]), (False, "error"))

    def test_corrupt_pages_republishes_with_per_deploy_backoff(self):
        # 13-dic: Pages sirvió 200 con 0 bytes. Hace falta republicar aunque
        # main esté fresco, pero en ventanas según la antigüedad del despliegue
        # servido (20, 50, 110, 230, ... min), nunca en cada pulso.
        def bad(age):
            return gate.PagesRead("corrupto", None, age, "data/lightning.json: HTTP 200 con 0 bytes")
        main = ago(15)
        hits = [age for age in range(0, 600) if gate.decide("rayos", NOW, main, None, None, bad(age))[0]]
        self.assertEqual(hits[:3], [20, 21, 22])
        self.assertNotIn(10, hits)                 # propagación: primeros 20 min sin actuar
        self.assertIn(50, hits)
        self.assertNotIn(80, hits)
        run, reason, level = gate.decide("rayos", NOW, main, None, None, bad(25))
        self.assertEqual((run, level), (True, "error"))
        self.assertIn("0 bytes", reason)
        # Sin Last-Modified: un intento cada MAX_GAP por hora del día.
        self.assertTrue(gate.decide("rayos", NOW.replace(hour=14, minute=5), main, None, None, bad(None))[0])
        self.assertFalse(gate.decide("rayos", NOW.replace(hour=14, minute=45), main, None, None, bad(None))[0])

    def test_corrupt_pages_never_retries_on_consecutive_pulses(self):
        # Peor caso: cada republicación vuelve a quedar dañada. Con pulsos cada
        # 10 min durante 12 h, nunca dos intentos seguidos y como máximo 3 por hora.
        deploy_at, attempts, previous = 0, [], False
        for minute in range(0, 12 * 60, 10):
            problem = gate.PagesRead("corrupto", None, minute - deploy_at, "x")
            run = gate.decide("rayos", NOW, ago(5), None, None, problem)[0]
            self.assertFalse(run and previous, f"dos intentos seguidos en el minuto {minute}")
            if run:
                attempts.append(minute)
                deploy_at = minute + 2            # el intento publica ~2 min después
            previous = run
        for hour in range(12):
            self.assertLessEqual(sum(hour * 60 <= m < hour * 60 + 60 for m in attempts), 3)

    def test_transport_failure_is_not_treated_as_corruption(self):
        self.assertFalse(gate.decide("rayos", NOW, ago(15), None, None, None)[0])

    def test_rules_are_independent_windows(self):
        # Contraejemplo de ChatGPT: pronóstico viejo FUERA de su ventana no debe
        # tapar a la observación pendiente que SÍ está en ventana.
        now = NOW.replace(hour=6, minute=28)                  # 5 min tras el 06:23
        for age in range(211, 600):
            if not gate.in_attempt_window(age, 210):
                break
        run, reason, _ = gate.decide("clima", now, now - dt.timedelta(minutes=age), None, None)
        self.assertTrue(run, reason)
        self.assertIn("observación diaria", reason)
        # Y al revés: observación fuera de ventana no tapa al pronóstico en ventana.
        now = NOW.replace(hour=6, minute=50)                  # 27 min: fuera de [0,20) y [30,50)
        run, reason, _ = gate.decide("clima", now, now - dt.timedelta(minutes=215), None, None)
        self.assertTrue(run, reason)
        # Pages atrasado en ventana con main viejo fuera de ventana.
        main = NOW - dt.timedelta(minutes=230)                # fuera de ventana de rayos
        self.assertFalse(gate.in_attempt_window(230, 80))
        self.assertTrue(gate.in_attempt_window(230, gate.PAGES_LAG))
        run, reason, _ = gate.decide("rayos", NOW, main, main - dt.timedelta(minutes=60))
        self.assertTrue(run)
        self.assertIn("Pages atrasado", reason)
        # Dato roto en ventana de recuperación + observación pendiente.
        run, reason, level = gate.decide("clima", NOW.replace(hour=8, minute=5), None, None, None)
        self.assertEqual((run, level), (True, "error"))

    def test_clima_runs_for_missing_daily_observation(self):
        late = NOW.replace(hour=6, minute=23)
        for minutes, expected in ((5, True), (25, False), (95, True)):
            now = late + dt.timedelta(minutes=minutes)
            main = now - dt.timedelta(minutes=60)          # pronóstico fresco
            self.assertEqual(self.d("clima", main, obs=None, now=now), expected, minutes)
            self.assertFalse(self.d("rayos", main, obs=None, now=now))


class RevalidateTests(unittest.TestCase):
    def test_no_windows_and_skips_if_already_refreshed(self):
        self.assertTrue(gate.revalidate("rayos", NOW, ago(100), None)[0])   # fuera de ventana: igual sigue
        self.assertFalse(gate.revalidate("rayos", NOW, ago(2), None)[0])    # otra ejecución actualizó
        self.assertTrue(gate.revalidate("rayos", NOW, None, None)[0])       # roto: intentar recuperar
        self.assertTrue(gate.revalidate("rayos", NOW, ago(5), ago(60))[0])  # Pages atrasado

    def test_revalidate_new_threshold_boundary_and_fresh_data(self):
        self.assertFalse(gate.revalidate("rayos", NOW, ago(79.99), ago(79.99))[0])
        go, reason = gate.revalidate("rayos", NOW, ago(80), ago(80))
        self.assertTrue(go)
        self.assertIn("umbral 80", reason)
        self.assertFalse(gate.revalidate("rayos", NOW, ago(2), ago(2))[0])

    def test_corrupt_pages_continues_without_windows(self):
        problem = gate.PagesRead("corrupto", None, 3, "index.html: HTTP 200 con 0 bytes")
        go, reason = gate.revalidate("rayos", NOW, ago(5), None, None, problem)
        self.assertTrue(go)
        self.assertIn("dañado", reason)

    def test_clima_continues_for_pending_observation(self):
        self.assertTrue(gate.revalidate("clima", NOW, ago(5), None, None)[0])
        self.assertFalse(gate.revalidate("clima", NOW, ago(5), None, FRESH_OBS)[0])


class ParseTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(gate.parse_utc("2026-12-13T01:14:55.230874Z").minute, 14)
        for bad in (None, "", "ayer", 5, "2026-12-13T01:14:55"):
            self.assertIsNone(gate.parse_utc(bad))


class IoTests(unittest.TestCase):
    def test_read_main_tolerates_bad_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / "data").mkdir()
            with patch.object(gate, "ROOT", root):
                self.assertIsNone(gate.read_main("rayos"))
                (root / "data/lightning.json").write_text("{roto")
                self.assertIsNone(gate.read_main("rayos"))
                (root / "data/lightning.json").write_text("[1, 2]")
                self.assertIsNone(gate.read_main("rayos"))
                (root / "data/lightning.json").write_text(json.dumps({"generated_at_utc": "2026-12-13T03:17:34Z"}))
                self.assertEqual(gate.read_main("rayos").hour, 3)

    def fake_pages(self, pages):
        return patch.object(gate, "_fetch", side_effect=lambda url, t: pages[url.split("/r/", 1)[1]])

    def test_read_pages_uses_published_path_and_tolerates_errors(self):
        now = dt.datetime(2026, 12, 13, 2, 0, tzinfo=dt.timezone.utc)
        lm = "Sun, 13 Dec 2026 01:30:00 GMT"
        body = json.dumps({"collected_at_utc": "2026-12-13T01:14:55Z"}).encode()
        html = b"<!doctype html><html><body>x</body></html>"
        pages = {"data/latest.json": (200, body, lm), "index.html": (200, html, lm)}
        with self.fake_pages(pages) as f:
            read = gate.read_pages("clima", "https://x.github.io/r/", now, files=["index.html", "data/latest.json"])
        self.assertEqual((read.state, read.time.hour, read.deploy_age), ("ok", 1, 30))
        self.assertEqual(f.call_args_list[0][0][0], "https://x.github.io/r/data/latest.json")
        self.assertEqual(f.call_count, 2, "el JSON propio no se pide dos veces")
        for exc in (OSError("caída"), TimeoutError(), ValueError("x"),
                    urllib.error.URLError("dns")):
            with patch("urllib.request.urlopen", side_effect=exc):
                read = gate.read_pages("rayos", "https://x.github.io/r/", now, files=["index.html"])
                self.assertEqual((read.state, read.time), ("transporte", None))

    def test_classify_distinguishes_transport_from_corrupt_content(self):
        now = dt.datetime(2026, 12, 13, 2, 0, tzinfo=dt.timezone.utc)
        f = "collected_at_utc"
        ok = json.dumps({f: "2026-12-13T01:14:55Z"}).encode()
        self.assertEqual(gate.classify_json(200, ok, f, now)[0], "ok")
        # Transporte: no se puede juzgar → la regla de Pages se omite.
        for status in (None, 429, 500, 503, 403):
            self.assertEqual(gate.classify_json(status, b"", f, now)[0], "transporte", status)
        # Corrupto: lo observado el 13-dic (200 con 0 bytes) y variantes.
        for status, body in ((200, b""), (200, b"  \n"), (200, b"{trunc"), (200, b"[1]"),
                             (200, b'{"otro": 1}'), (200, json.dumps({f: "ayer"}).encode()),
                             (200, json.dumps({f: "2026-12-13T03:00:00Z"}).encode()),  # futura
                             (404, b"<html>404</html>")):
            with self.subTest(body=body):
                self.assertEqual(gate.classify_json(status, body, f, now)[0], "corrupto")
        self.assertEqual(gate.classify_html(200, b"<html></html>")[0], "ok")
        self.assertEqual(gate.classify_html(200, b"")[0], "corrupto")
        self.assertEqual(gate.classify_html(200, b"<html><body>cortad")[0], "corrupto")
        self.assertEqual(gate.classify_html(None, b"")[0], "transporte")
        self.assertEqual(gate.classify_html(502, b"")[0], "transporte")

    def test_watches_every_critical_file_of_main(self):
        # Hallazgo de ChatGPT: la incidencia real vació observations, skill,
        # rosariosc y archive_index; la compuerta debe verlos también.
        now = dt.datetime(2026, 12, 13, 2, 0, tzinfo=dt.timezone.utc)
        lm = "Sun, 13 Dec 2026 01:20:00 GMT"
        own = json.dumps({"generated_at_utc": "2026-12-13T01:50:00Z"}).encode()
        files = ["index.html", "data/archive_index.json", "data/lightning.json",
                 "data/observations.json", "data/skill.json"]
        good = {"index.html": (200, b"<html></html>", lm), "data/lightning.json": (200, own, lm),
                "data/archive_index.json": (200, b"{}", lm), "data/observations.json": (200, b"[]", lm),
                "data/skill.json": (200, b"{}", lm)}
        for name, bad in (("data/observations.json", (200, b"", lm)), ("data/skill.json", (200, b"{x", lm)),
                          ("data/archive_index.json", (404, b"", lm)), ("index.html", (200, b"", lm))):
            for kind_own in ("rayos",):
                with self.subTest(name):
                    pages = dict(good, **{name: bad})
                    with self.fake_pages(pages):
                        read = gate.read_pages(kind_own, "https://x.github.io/r/", now, files=files)
                    self.assertEqual((read.state, read.deploy_age), ("corrupto", 40))
                    self.assertIn(name, read.detail)
        # Un archivo sin respuesta no es daño y no tapa la hora propia.
        with self.fake_pages(dict(good, **{"data/skill.json": (None, b"", None)})):
            read = gate.read_pages("rayos", "https://x.github.io/r/", now, files=files)
        self.assertEqual((read.state, read.time.minute), ("ok", 50))
        # Daño en otro archivo aunque el propio no responda.
        with self.fake_pages(dict(good, **{"data/lightning.json": (None, b"", None),
                                           "data/skill.json": (200, b"", lm)})):
            self.assertEqual(gate.read_pages("rayos", "https://x.github.io/r/", now, files=files).state, "corrupto")

    def test_critical_files_come_from_main_only(self):
        with tempfile.TemporaryDirectory() as d:
            root = pathlib.Path(d)
            (root / "data" / "forecast_archive").mkdir(parents=True)
            (root / "index.html").write_text("<html></html>")
            for name in ("latest.json", "lightning.json"):
                (root / "data" / name).write_text("{}")
            (root / "data" / "forecast_archive" / "x.json").write_text("{}")
            with patch.object(gate, "ROOT", root):
                self.assertEqual(gate.critical_files(), ["index.html", "data/latest.json", "data/lightning.json"])
        # En el repositorio real: INIA no está en main y no se exige.
        self.assertNotIn("data/inia_la_estanzuela.json", gate.critical_files())
        self.assertIn("data/observations.json", gate.critical_files())

    def test_pages_reading_is_bounded_in_time(self):
        now = dt.datetime(2026, 12, 13, 2, 0, tzinfo=dt.timezone.utc)
        ticks = itertools.count(0, 10)            # cada pedido «tarda» 10 s
        files = [f"data/f{i}.json" for i in range(20)]
        pages = {f: (200, b"{}", None) for f in files}
        pages["data/latest.json"] = (200, json.dumps({"collected_at_utc": "2026-12-13T01:00:00Z"}).encode(), None)
        with self.fake_pages(pages) as f, patch("sys.stdout", new=io.StringIO()) as out:
            read = gate.read_pages("clima", "https://x/r/", now, budget=45, clock=lambda: next(ticks), files=files)
        self.assertLessEqual(f.call_count, 1 + 5)
        self.assertEqual(read.state, "ok")
        self.assertIn("Sin tiempo para revisar", out.getvalue())
        self.assertLessEqual(gate.PAGES_TIMEOUT * 2 + gate.PAGES_BUDGET, 120, "cabe en el trabajo «decidir»")

    def run_main(self, argv, main_time=None, pages_time=None, obs_time=None, pages=None):
        if pages is None:
            pages = (gate.PagesRead("ok", pages_time, 0, "ok") if pages_time is not None
                     else gate.PAGES_TRANSPORT)
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / "out"
            env = {"GITHUB_REPOSITORY": "Super18rosario/mi-clima-rosario", "GITHUB_OUTPUT": str(out)}
            with patch.dict(os.environ, env), \
                    patch.object(gate, "read_main", return_value=main_time), \
                    patch.object(gate, "read_pages", return_value=pages) as rp, \
                    patch.object(gate, "read_time", return_value=obs_time), \
                    patch("sys.stdout", new=io.StringIO()) as stdout:
                os.environ.pop("PAGES_URL", None)
                code = gate.main(argv)
            return code, out.read_text(), stdout.getvalue(), rp

    def test_modes_write_their_output_and_never_fail(self):
        code, out, log, rp = self.run_main(["x", "decidir", "rayos"])
        self.assertEqual(code, 0)
        self.assertRegex(out, r"^ejecutar=(true|false)\n$")
        self.assertIn("::error::", log)            # dato ausente: aviso explícito
        self.assertIn("::warning::", log)          # Pages inaccesible
        self.assertEqual(rp.call_args[0][1], "https://super18rosario.github.io/mi-clima-rosario/")
        code, out, _, _ = self.run_main(["x", "revalidar", "clima"], main_time=dt.datetime.now(dt.timezone.utc),
                                        obs_time=dt.datetime.now(dt.timezone.utc))
        self.assertEqual((code, out), (0, "continuar=false\n"))
        bad = gate.PagesRead("corrupto", None, 25, "data/latest.json: HTTP 200 con 0 bytes")
        code, out, log, _ = self.run_main(["x", "decidir", "clima"], main_time=dt.datetime.now(dt.timezone.utc),
                                          obs_time=dt.datetime.now(dt.timezone.utc), pages=bad)
        self.assertEqual((code, out), (0, "ejecutar=true\n"))
        self.assertIn("::error::Pages sirve contenido dañado", log)
        self.assertNotIn("::warning::No se pudo leer", log)
        code, out, _, _ = self.run_main(["x", "observacion"], obs_time=None)
        self.assertEqual((code, out), (0, "pendiente=true\npendiente_inia=true\n"))


if __name__ == "__main__":
    unittest.main()
