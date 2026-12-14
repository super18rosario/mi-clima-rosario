"""Verificación posterior a la publicación en Pages (sin red)."""
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import pages_publish_check as check

INDEX = b"<!doctype html><html><body>Mi Clima</body></html>"
LATEST = json.dumps({"collected_at_utc": "2026-12-13T21:01:19Z"}).encode()
LIGHTNING = json.dumps({"generated_at_utc": "2026-12-13T20:26:58Z"}).encode()


class Site:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        (root / "data" / "forecast_archive").mkdir(parents=True)
        (root / "index.html").write_bytes(INDEX)
        (root / "data" / "latest.json").write_bytes(LATEST)
        (root / "data" / "lightning.json").write_bytes(LIGHTNING)
        (root / "data" / "forecast_archive" / "2026-12-01.json").write_bytes(b"{}")  # no crítico
        (root / "service-worker.js").write_bytes(b"//")
        self.root = root


class Pages:
    """Sirve, por ronda, lo indicado en `plan` (archivo → lista de (status, cuerpo) por ronda)."""

    def __init__(self, plan, default):
        self.plan, self.default, self.calls, self.round = plan, default, [], 0

    def fetch(self, url):
        name = url.split("/sitio/", 1)[1].split("?", 1)[0]
        self.calls.append(url)
        rounds = self.plan.get(name)
        if rounds is None:
            return 200, self.default[name]
        return rounds[min(self.round, len(rounds) - 1)]

    def sleep(self, _):
        self.round += 1


def run(plan, **kw):
    site = Site()
    default = {"index.html": INDEX, "data/latest.json": LATEST, "data/lightning.json": LIGHTNING}
    pages = Pages(plan, default)
    result = check.check(site.root, "https://x.github.io/sitio", fetcher=pages.fetch, sleep=pages.sleep, **kw)
    return result, pages


class CheckTests(unittest.TestCase):
    def test_critical_files_are_index_and_top_level_data_json(self):
        site = Site()
        self.assertEqual(check.critical_files(site.root),
                         ["index.html", "data/latest.json", "data/lightning.json"])

    def test_identical_site_passes_in_one_round(self):
        result, pages = run({})
        self.assertEqual(set(result.values()), {"igual"})
        self.assertEqual(len(pages.calls), 3 * check.SAMPLES)
        self.assertEqual(len(set(pages.calls)), len(pages.calls), "cada pedido evita la caché del borde")

    def test_empty_200_is_corruption(self):
        # 13-dic: HTTP 200 con 0 bytes en index.html y JSON.
        for name in ("index.html", "data/latest.json"):
            with self.subTest(name):
                result, _ = run({name: [(200, b"")]})
                self.assertEqual(result[name], "corrupto")

    def test_one_bad_sample_of_three_is_enough(self):
        responses = iter([(200, LATEST), (200, b""), (200, LATEST)] * 10)
        site = Site()
        result = check.check(site.root, "https://x/sitio",
                             fetcher=lambda u: next(responses) if "latest" in u else
                             (200, INDEX if u.split("/sitio/")[1].startswith("index") else LIGHTNING),
                             sleep=lambda s: None)
        self.assertEqual(result["data/latest.json"], "corrupto")

    def test_corruption_dominates_other_samples(self):
        # Una copia vacía entre fallos de red o versiones viejas sigue siendo daño.
        for other in ((None, b""), (503, b""), (200, json.dumps({"collected_at_utc": "x"}).encode())):
            with self.subTest(other):
                responses = iter([other, (200, b""), other] * check.ROUNDS)
                site = Site()
                result = check.check(site.root, "https://x/sitio",
                                     fetcher=lambda u: next(responses) if "latest" in u else
                                     (200, INDEX if "index" in u else LIGHTNING),
                                     sleep=lambda s: None)
                self.assertEqual(result["data/latest.json"], "corrupto")
        self.assertEqual(check.worst(["transporte", "propagación"]), "transporte")
        self.assertEqual(check.worst(["igual", "propagación"]), "propagación")

    def test_invalid_json_truncated_html_and_404_are_corruption(self):
        result, _ = run({"data/lightning.json": [(200, b'{"generated')],
                         "index.html": [(200, b"<html><body>cort")],
                         "data/latest.json": [(404, b"")]})
        self.assertEqual(set(result.values()), {"corrupto"})

    def test_old_valid_version_is_propagation_then_resolves(self):
        old = json.dumps({"collected_at_utc": "2026-12-13T18:26:00Z"}).encode()
        result, pages = run({"data/latest.json": [(200, old), (200, LATEST)]})
        self.assertEqual(result["data/latest.json"], "igual")
        self.assertEqual(pages.round, 1)
        result, _ = run({"data/latest.json": [(200, old)]})
        self.assertEqual(result["data/latest.json"], "propagación")

    def test_corruption_is_sticky_across_rounds(self):
        # 14-dic: la misma publicación sirve un archivo vacío en un pedido y
        # completo en el siguiente. Visto vacío una vez → dañado.
        result, _ = run({"data/latest.json": [(200, b""), (200, LATEST)]})
        self.assertEqual(result["data/latest.json"], "corrupto")

    def test_every_round_covers_all_files(self):
        # Hallazgo de ChatGPT: el daño cambia de archivo entre rondas. Si en la
        # ronda 1 latest está en propagación e index está bien, y en la ronda 2
        # index aparece vacío, debe detectarse (antes solo se re-medía latest).
        old = json.dumps({"collected_at_utc": "2026-12-13T18:26:00Z"}).encode()
        result, pages = run({"data/latest.json": [(200, old), (200, LATEST)],
                             "index.html": [(200, INDEX), (200, b"")]})
        self.assertEqual(result["index.html"], "corrupto")
        self.assertEqual(pages.round, 1)
        names = [u.split("/sitio/")[1].split("?")[0] for u in pages.calls]
        self.assertEqual(names.count("index.html"), 2 * check.SAMPLES)

    def test_success_needs_a_complete_clean_round(self):
        old = json.dumps({"collected_at_utc": "2026-12-13T18:26:00Z"}).encode()
        result, pages = run({"data/latest.json": [(200, old), (200, LATEST)]})
        self.assertEqual(check.verdict(result), "ok")
        self.assertEqual(len(pages.calls), 2 * 3 * check.SAMPLES, "la ronda final mide los 3 archivos")
        # Si el plazo corta la ronda final, no hay cobertura: no verificada.
        clock = [0.0]
        def tick(url):
            clock[0] += 10
            return 200, {"index.html": INDEX, "data/latest.json": LATEST, "data/lightning.json": LIGHTNING}[
                url.split("/sitio/")[1].split("?")[0]]
        site = Site()
        result = check.check(site.root, "https://x/sitio", fetcher=tick, deadline=50,
                             sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
        self.assertEqual(check.verdict(result), "no_verificada")
        self.assertIn("igual", result.values(), "lo medido estaba bien, pero faltó cobertura")

    def test_transport_errors_are_not_corruption(self):
        for status in (None, 429, 500, 503, 403):
            with self.subTest(status):
                result, _ = run({"data/latest.json": [(status, b"")]})
                self.assertEqual(result["data/latest.json"], "transporte")

    def test_rounds_are_bounded(self):
        _, pages = run({"data/latest.json": [(None, b"")]})
        self.assertEqual(pages.round, check.ROUNDS - 1)

    def test_valid_but_different_in_every_round_is_not_verified(self):
        # Hallazgo de ChatGPT: contenido válido pero distinto del artefacto
        # durante todas las rondas no puede quedar como éxito.
        old = json.dumps({"collected_at_utc": "2026-12-13T18:26:00Z"}).encode()
        result, pages = run({"data/latest.json": [(200, old)]})
        self.assertEqual(pages.round, check.ROUNDS - 1)
        self.assertEqual(result["data/latest.json"], "propagación")
        self.assertEqual(check.verdict(result), "no_verificada")
        result, _ = run({"data/latest.json": [(None, b"")]})
        self.assertEqual(check.verdict(result), "no_verificada")
        self.assertEqual(check.verdict({"a": "igual"}), "ok")
        self.assertEqual(check.verdict({"a": "corrupto", "b": "propagación"}), "danada")
        self.assertEqual(check.verdict({}), "danada")

    def test_total_time_is_bounded_including_slow_requests(self):
        # Hallazgo de ChatGPT: contar los pedidos secuenciales, no solo las pausas.
        clock = [0.0]
        def slow(url):
            clock[0] += check.TIMEOUT                # cada pedido agota su timeout
            return None, b""
        site = Site()
        many = site.root / "data"
        for i in range(30):
            (many / f"extra{i:02d}.json").write_text("{}")
        result = check.check(site.root, "https://x/sitio", fetcher=slow,
                             sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])
        self.assertLessEqual(clock[0], check.DEADLINE + check.TIMEOUT)
        self.assertEqual(set(result.values()), {"transporte"})
        self.assertEqual(check.verdict(result), "no_verificada")
        # Plazo + último pedido + arranque caben en el timeout-minutes: 3 del paso.
        self.assertLess(check.DEADLINE + check.TIMEOUT + 20, 180)


class MainTests(unittest.TestCase):
    def run_main(self, result, page_url="https://x.github.io/sitio/", output=None):
        env = {"PAGE_URL": page_url} if page_url else {}
        with patch.dict(os.environ, env, clear=False), patch.object(check, "check", return_value=result), \
                patch("sys.stdout", new=io.StringIO()) as out:
            if not page_url:
                os.environ.pop("PAGE_URL", None)
            # Nunca escribir en el GITHUB_OUTPUT real del CI.
            if output:
                os.environ["GITHUB_OUTPUT"] = output
            else:
                os.environ.pop("GITHUB_OUTPUT", None)
            code = check.main(["x", "_publish"])
        return code, out.getvalue()

    def test_writes_verdict_output(self):
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / "out"
            for result, expected in (({"a": "igual"}, "ok"), ({"a": "transporte"}, "no_verificada"),
                                     ({"a": "corrupto"}, "danada")):
                self.run_main(result, output=str(out))
                self.assertTrue(out.read_text().endswith(f"verificacion={expected}\n"))

    def test_exit_codes(self):
        code, log = self.run_main({"index.html": "igual", "data/latest.json": "igual"})
        self.assertEqual(code, 0)
        self.assertIn("2 archivos idénticos", log)
        code, log = self.run_main({"index.html": "corrupto", "data/latest.json": "igual"})
        self.assertEqual(code, 1)
        self.assertIn("::error::", log)
        self.assertIn("dañados", log)
        code, log = self.run_main({"index.html": "propagación", "data/latest.json": "transporte"})
        self.assertEqual(code, 1)
        self.assertIn("::error::Publicación NO verificada (no dañada)", log)
        self.assertNotIn("dañados", log)
        self.assertEqual(self.run_main({})[0], 1)
        self.assertEqual(self.run_main({"index.html": "igual"}, page_url="")[0], 1)


if __name__ == "__main__":
    unittest.main()
