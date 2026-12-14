"""Guardián del reintento de publicación en Pages (sin red)."""
import io
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import pages_retry_guard as guard


class DecideTests(unittest.TestCase):
    def test_no_deployment_allows_retry(self):
        # Respuesta real observada en Actions para una versión sin despliegue.
        self.assertEqual(guard.decide(200, "")[0], "reintentar")

    def test_404_is_not_taken_as_missing_deployment(self):
        # Un 404 también puede ser falta de acceso: solo el 200 vacío comprobado
        # en Actions (49128822949) permite reintentar.
        decision, reason = guard.decide(404, None)
        self.assertEqual(decision, "detener")
        self.assertIn("HTTP 404", reason)

    def test_succeeded_deployment_needs_no_retry(self):
        self.assertEqual(guard.decide(200, "succeed")[0], "publicado")

    def test_final_failure_states_are_not_retried_with_same_sha(self):
        # Producción 13-dic (49157452371, 49157452485): tras «deployment_cancelled»,
        # un nuevo despliegue con el mismo SHA leyó ese estado y falló en 5 s.
        for status in ("deployment_failed", "deployment_cancelled", "deployment_lost",
                       "deployment_perms_error", "deployment_content_failed"):
            with self.subTest(status):
                decision, reason = guard.decide(200, status)
                self.assertEqual(decision, "detener")
                self.assertIn("mismo SHA", reason)

    def test_active_or_unknown_states_block_retry(self):
        for status in ("deployment_queued", "deployment_in_progress", "syncing_files",
                       "updating_pages", "deployment_attempt_error", "algo_nuevo", None):
            with self.subTest(status):
                decision, reason = guard.decide(200, status)
                self.assertEqual(decision, "detener")
                self.assertIn("solaparse", reason)

    def test_api_errors_block_retry(self):
        for http in (None, 401, 403, 404, 500, 502):
            with self.subTest(http):
                self.assertEqual(guard.decide(http, None)[0], "detener")


class FetchTests(unittest.TestCase):
    def test_reads_status_and_uses_sha_and_token(self):
        class R(io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with patch("urllib.request.urlopen", return_value=R(b'{"status": "succeed"}')) as op:
            self.assertEqual(guard.fetch_status("o/r", "abc", "tk"), (200, "succeed"))
        req = op.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.github.com/repos/o/r/pages/deployments/abc")
        self.assertEqual(req.get_header("Authorization"), "Bearer tk")

    def test_http_and_network_errors(self):
        err = urllib.error.HTTPError("u", 503, "x", {}, None)
        with patch("urllib.request.urlopen", side_effect=err):
            self.assertEqual(guard.fetch_status("o/r", "s", "t"), (503, None))
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("caída")):
            self.assertEqual(guard.fetch_status("o/r", "s", "t"), (None, None))
        with patch("urllib.request.urlopen", side_effect=TimeoutError()):
            self.assertEqual(guard.fetch_status("o/r", "s", "t"), (None, None))


class MainTests(unittest.TestCase):
    def run_main(self, fetched, argv=("x",)):
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / "out"
            env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "s", "GITHUB_TOKEN": "t", "GITHUB_OUTPUT": str(out)}
            with patch.dict(os.environ, env), patch.object(guard, "fetch_status", return_value=fetched), \
                    patch("sys.stdout", new=io.StringIO()) as stdout:
                code = guard.main(argv)
            return code, out.read_text(), stdout.getvalue()

    def test_retry_path_succeeds_with_warning(self):
        code, out, log = self.run_main((200, ""))
        self.assertEqual((code, out), (0, "reintentar=true\npublicado=false\n"))
        self.assertIn("::warning::", log)

    def test_blocked_path_fails_explicitly(self):
        code, out, log = self.run_main((200, "deployment_in_progress"))
        self.assertEqual((code, out), (1, "reintentar=false\npublicado=false\n"))
        self.assertIn("::error::", log)
        code, out, _ = self.run_main((None, None))
        self.assertEqual((code, out), (1, "reintentar=false\npublicado=false\n"))
        code, out, _ = self.run_main((404, None))
        self.assertEqual((code, out), (1, "reintentar=false\npublicado=false\n"))
        code, out, log = self.run_main((200, "deployment_cancelled"))
        self.assertEqual((code, out), (1, "reintentar=false\npublicado=false\n"))
        self.assertIn("::error::", log)

    def test_already_published_does_not_fail(self):
        code, out, log = self.run_main((200, "succeed"))
        self.assertEqual((code, out), (0, "reintentar=false\npublicado=true\n"))
        self.assertIn("::warning::", log)


    def test_before_publishing(self):
        # Sin despliegue para este SHA: publica.
        code, out, _ = self.run_main((200, ""), ("x", "previo"))
        self.assertEqual((code, out), (0, "publicar=true\n"))
        # Cualquier despliegue previo del mismo SHA (13-dic: «deployment_failed»
        # de rayos y luego clima con 0 bytes), incluso «succeed»: no publica, en verde.
        for status in ("deployment_failed", "succeed", "deployment_in_progress", "algo_nuevo"):
            with self.subTest(status):
                code, out, log = self.run_main((200, status), ("x", "previo"))
                self.assertEqual((code, out), (0, "publicar=false\n"))
                self.assertIn("::warning::", log)
                self.assertIn("mismo SHA", log)
        # API dudosa (404 incluido) o sin red: no publica y termina en error.
        for fetched in ((404, None), (403, None), (500, None), (None, None), (200, None)):
            with self.subTest(fetched):
                code, out, log = self.run_main(fetched, ("x", "previo"))
                self.assertEqual((code, out), (1, "publicar=false\n"))
                self.assertIn("::error::", log)

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(SystemExit):
            self.run_main((200, ""), ("x", "otro"))


if __name__ == "__main__":
    unittest.main()
