"""Reglas de concurrencia entre workflows (lectura de texto, sin PyYAML ni red)."""
import pathlib
import re
import unittest

WF = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"


def text(name):
    return (WF / name).read_text(encoding="utf-8")


def group(source):
    match = re.search(r"^concurrency:\s*\n\s+group:\s*(\S+)", source, re.M)
    return match.group(1) if match else None


def steps_of(source):
    """Pasos del único trabajo, como bloques de texto que empiezan en «      - »."""
    body = source.split("\n    steps:\n", 1)[1]
    return ["      - " + s for s in re.split(r"^      - ", body, flags=re.M)[1:]]


class WorkflowConcurrencyTests(unittest.TestCase):
    def test_only_clima_and_rayos_deploy_pages_in_one_group(self):
        deployers = sorted(p.name for p in WF.glob("*.yml") if "deploy-pages" in p.read_text(encoding="utf-8"))
        self.assertEqual(deployers, ["clima.yml", "rayos.yml"])
        self.assertEqual(group(text("clima.yml")), group(text("rayos.yml")))
        for name in deployers:
            self.assertRegex(text(name), r"cancel-in-progress:\s*false")

    def test_rosariosc_commits_only_and_has_own_queue(self):
        source = text("rosariosc.yml")
        self.assertNotIn("deploy-pages", source)
        self.assertNotIn("pages: write", source)
        self.assertNotEqual(group(source), group(text("clima.yml")))
        self.assertIn("data/rosariosc_history", source)

    def test_every_pushing_workflow_retries_and_skips_ci(self):
        for path in WF.glob("*.yml"):
            source = path.read_text(encoding="utf-8")
            if "git push" not in source:
                continue
            with self.subTest(path.name):
                self.assertRegex(source, r"for intento in 1 2 3")
                for message in re.findall(r"git commit -m '([^']+)'", source):
                    self.assertIn("[skip ci]", message)

    def test_publishers_sync_main_before_building_page(self):
        for name in ("clima.yml", "rayos.yml"):
            source = text(name)
            self.assertLess(source.index("git reset --hard origin/main\n      - name: Preparar"),
                            source.index("cp -R data _publish/"))

    def test_diagnostics_are_read_only(self):
        for path in WF.glob("*.yml"):
            if path.name in ("clima.yml", "rayos.yml", "rosariosc.yml", "recuperar-historico.yml"):
                continue
            with self.subTest(path.name):
                source = path.read_text(encoding="utf-8")
                self.assertIn("contents: read", source)
                self.assertNotIn("git push", source)

    def test_history_recovery_shares_rosariosc_queue_and_is_manual(self):
        source = text("recuperar-historico.yml")
        self.assertEqual(group(source), group(text("rosariosc.yml")))
        self.assertNotIn("schedule", source)
        self.assertNotIn("deploy-pages", source)
        self.assertNotIn("secrets.", source)
        self.assertIn("fetch-depth: 0", source)

    def test_publishers_retry_pages_deploy_once_and_fail_explicitly(self):
        for name in ("clima.yml", "rayos.yml"):
            with self.subTest(name):
                source = text(name)
                steps = steps_of(source)
                deploys = [s for s in steps if "uses: actions/deploy-pages@" in s]
                self.assertEqual(len(deploys), 2, "un intento y un solo reintento")
                first, retry = deploys
                self.assertIn("id: deployment\n", first)
                self.assertRegex(first, r"continue-on-error:\s*true")
                # El reintento solo corre si falló el primero y su fallo NO se oculta.
                self.assertIn("id: deployment_retry", retry)
                self.assertIn("if: steps.comprobar.outputs.reintentar == 'true'", retry)
                self.assertNotRegex(retry, r"(?m)^\s+continue-on-error:", "un fallo final debe fallar el trabajo")
                # Cada intento vence antes que el trabajo y cancela su propio
                # despliegue: 2 x 10 min + 30 s de espera + 20 s de consulta del
                # guardián + 5 min para los pasos previos (máx. medido: 3,2 min)
                # < timeout-minutes.
                job_minutes = int(re.search(r"timeout-minutes:\s*(\d+)", source).group(1))
                total_ms = 30000 + 20000
                for step in deploys:
                    ms = int(re.search(r"timeout:\s*(\d+)", step).group(1))
                    # Ni menos que el valor por defecto de deploy-pages (con 4 min
                    # Pages canceló un despliegue en cola el 13-dic), ni más que su máximo.
                    self.assertEqual(ms, 600000)
                    total_ms += ms
                self.assertLess(total_ms + 5 * 60000, job_minutes * 60000,
                                "margen de 5 min para los pasos previos")
                # Entre intentos: solo si hubo fallo, aviso visible, espera y
                # guardián que impide reintentar sobre un despliegue aún activo.
                guard = steps[steps.index(retry) - 1]
                self.assertIn("id: comprobar", guard)
                self.assertIn("if: steps.deployment.outcome == 'failure'", guard)
                self.assertIn("::warning::", guard)
                self.assertLess(guard.index("sleep "), guard.index("python scripts/pages_retry_guard.py"))
                self.assertIn("GITHUB_TOKEN: ${{ github.token }}", guard)
                self.assertNotRegex(guard, r"(?m)^\s+continue-on-error:", "si el guardián dice no, el trabajo falla")
                # La URL del entorno sale del intento que realmente funcionó
                # (deploy-pages fija page_url aunque luego falle la verificación).
                self.assertIn("url: ${{ steps.deployment.outcome == 'success' && "
                              "steps.deployment.outputs.page_url || "
                              "steps.deployment_retry.outputs.page_url }}", source)
                # Ningún otro paso del trabajo queda tras la publicación.
                self.assertIs(steps[-1], retry)

    def test_pull_request_tests_are_read_only(self):
        source = text("pruebas.yml")
        self.assertIn("pull_request", source)
        self.assertIn("contents: read", source)
        self.assertNotIn("git push", source)

if __name__ == "__main__":
    unittest.main()
