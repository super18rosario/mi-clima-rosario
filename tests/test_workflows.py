"""Reglas de concurrencia entre workflows (lectura de texto, sin PyYAML ni red)."""
import pathlib
import re
import unittest

WF = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"


def text(name):
    return (WF / name).read_text(encoding="utf-8")


def group(source):
    # Global o a nivel de trabajo (clima/rayos la declaran en el trabajo que publica).
    match = re.search(r"^\s*concurrency:\s*\n\s+group:\s*(\S+)", source, re.M)
    return match.group(1) if match else None


PUBLISH_JOB = {"clima.yml": "actualizar", "rayos.yml": "rayos"}


def publish_job(name):
    """Texto del trabajo que publica (clima/rayos tienen antes el trabajo «decidir»)."""
    return text(name).split(f"\n  {PUBLISH_JOB[name]}:\n", 1)[1]


def steps_of(source):
    """Pasos del trabajo dado, como bloques de texto que empiezan en «      - »."""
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
                source = publish_job(name)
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
                # La URL del entorno: la del reintento si corrió; si no, la del
                # intento 1 (deploy-pages fija page_url antes de verificar, así que
                # existe también cuando el guardián lo encuentra publicado).
                self.assertIn("url: ${{ steps.deployment_retry.outputs.page_url || "
                              "steps.deployment.outputs.page_url }}", source)
                # Ningún otro paso del trabajo queda tras la publicación.
                self.assertIs(steps[-1], retry)
    def test_publishers_gate_rosariosc_pulse_without_new_permissions(self):
        for name, kind, job in (("clima.yml", "clima", "actualizar"), ("rayos.yml", "rayos", "rayos")):
            with self.subTest(name):
                source = text(name)
                # Disparo por el pulso de Rosario SC, solo desde main.
                self.assertRegex(source, r"workflow_run:\s*\n(\s+#.*\n)*\s+workflows: \['Rosario SC - temperatura propia'\]")
                pulse = source.split("  workflow_run:\n", 1)[1].split("\n  schedule:", 1)[0]
                self.assertIn("types: [completed]", pulse)
                self.assertIn("branches: [main]", pulse)
                # Permisos globales sin cambios y sin actions: write en ningún lado.
                self.assertIn("permissions:\n  contents: write\n  pages: write\n  id-token: write\n", source)
                self.assertNotIn("actions:", source)
                # «decidir»: solo lectura, sin entorno, script correcto, y deja
                # pasar siempre los disparos que no son workflow_run (cron, push, manual).
                decidir = source.split("\n  decidir:\n", 1)[1].split(f"\n  {job}:\n", 1)[0]
                self.assertIn("permissions:\n      contents: read", decidir)
                self.assertNotIn("environment", decidir)
                self.assertIn(f"python3 scripts/freshness_gate.py decidir {kind}", decidir)
                self.assertIn('if [ "$GITHUB_EVENT_NAME" != "workflow_run" ]', decidir)
                # El trabajo que publica depende de la decisión y lleva la cola.
                publish = source.split(f"\n  {job}:\n", 1)[1]
                self.assertIn("needs: decidir", publish)
                self.assertIn("if: needs.decidir.outputs.ejecutar == 'true'", publish)
                self.assertIn("group: mi-clima-publicar", publish.split("steps:", 1)[0])
        # Rosario SC no cambia: sin dependencia de clima/rayos.
        self.assertNotIn("workflow_run", text("rosariosc.yml"))

    def test_clima_daily_observation_only_cron_manual_or_pending(self):
        steps = steps_of(publish_job("clima.yml"))
        diaria = next(s for s in steps if "id: diaria" in s)
        self.assertIn("python3 scripts/freshness_gate.py observacion", diaria)
        for script, marker in (("python scripts/observe.py", "steps.diaria.outputs.pendiente == 'true'"),
                               ("python scripts/inia.py", "steps.diaria.outputs.pendiente_inia == 'true'")):
            step = next(s for s in steps if script in s)
            with self.subTest(script):
                self.assertLess(steps.index(diaria), steps.index(step))
                # Un pulso no la corre salvo que falte (cron no ejecutado o reemplazado en la cola).
                self.assertNotIn("workflow_run", step)
                self.assertRegex(step, r"if: .*github\.event_name == 'workflow_dispatch'")
                self.assertIn("github.event.schedule == '23 6 * * *'", step)
                self.assertIn(marker, step)

    def test_publish_job_revalidates_under_lock_before_any_work(self):
        cond = "steps.revalidar.outputs.continuar == 'true'"
        for name, kind in (("clima.yml", "clima"), ("rayos.yml", "rayos")):
            with self.subTest(name):
                steps = steps_of(publish_job(name))
                names = [s.split("\n", 1)[0] for s in steps]
                reval = next(i for i, s in enumerate(steps) if "id: revalidar" in s)
                # Antes: solo descargar y sincronizar main (checkout actualizado).
                self.assertIn("uses: actions/checkout@", steps[0])
                self.assertIn("git pull --ff-only origin main", steps[reval - 1])
                self.assertEqual(reval, 2, names)
                self.assertIn(f"python3 scripts/freshness_gate.py revalidar {kind}", steps[reval])
                self.assertIn('if [ "$GITHUB_EVENT_NAME" != "workflow_run" ]', steps[reval])
                self.assertNotRegex(steps[reval], r"(?m)^        if: ")
                # Después: todo paso depende de la revalidación (los dos del
                # reintento dependen del intento 1, que a su vez depende de ella).
                for step in steps[reval + 1:]:
                    with self.subTest(step.split("\n", 1)[0]):
                        cond_line = re.search(r"(?m)^        if: (.*)$", step).group(1)
                        self.assertTrue(cond_line.startswith(cond)
                                        or cond_line in ("steps.deployment.outcome == 'failure'",
                                                         "steps.comprobar.outputs.reintentar == 'true'"),
                                        cond_line)

    def test_pull_request_tests_are_read_only(self):
        source = text("pruebas.yml")
        self.assertIn("pull_request", source)
        self.assertIn("contents: read", source)
        self.assertNotIn("git push", source)

def evaluate(expr, ctx):
    """Evalúa el subconjunto de expresiones de Actions que usan estos pasos:
    contextos steps.*, literales '...', ==, && y || (semántica de JavaScript:
    devuelven un operando; la cadena vacía es falsa)."""
    def atom(token):
        if token.startswith("'"):
            return token.strip("'")
        value = ctx
        for part in token.split("."):
            value = value.get(part, {}) if isinstance(value, dict) else ""
        return value if isinstance(value, str) else ""

    def compare(part):
        if "==" in part:
            left, right = (atom(x.strip()) for x in part.split("=="))
            return left == right
        return atom(part.strip())

    result = None
    for alternative in expr.split("||"):
        value = None
        for part in alternative.split("&&"):
            value = compare(part)
            if not value:
                break
        result = value
        if value:
            return value
    return result


def simulate_publish(source, first_ok, first_url, fetched, retry_ok=True):
    """Simula los pasos de publicación con el guardián real (fetch simulado).
    Devuelve (trabajo_verde, url_del_entorno, reintentó)."""
    import io
    import os
    import sys
    import tempfile
    from unittest.mock import patch
    sys.path.insert(0, str(WF.parents[1] / "scripts"))
    import pages_retry_guard as guard

    steps = {"deployment": {"outcome": "success" if first_ok else "failure",
                            "outputs": {"page_url": first_url}}}
    job_ok = True
    guard_step = next(s for s in steps_of(source) if "id: comprobar" in s)
    retry_step = next(s for s in steps_of(source) if "id: deployment_retry" in s)
    cond = lambda step: re.search(r"(?m)^\s+if:\s*(.+)$", step).group(1)
    if evaluate(cond(guard_step), {"steps": steps}):
        with tempfile.TemporaryDirectory() as d:
            out = pathlib.Path(d) / "out"
            env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "s", "GITHUB_TOKEN": "t", "GITHUB_OUTPUT": str(out)}
            with patch.dict(os.environ, env), patch.object(guard, "fetch_status", return_value=fetched), \
                    patch("sys.stdout", new=io.StringIO()):
                code = guard.main()
            outputs = dict(line.split("=", 1) for line in out.read_text().split())
        steps["comprobar"] = {"outcome": "success" if code == 0 else "failure", "outputs": outputs}
        job_ok = code == 0
    retried = bool(job_ok and evaluate(cond(retry_step), {"steps": steps}))
    if retried:
        steps["deployment_retry"] = {"outcome": "success" if retry_ok else "failure",
                                     "outputs": {"page_url": "https://retry/"}}
        job_ok = retry_ok
    url_expr = re.search(r"url: \$\{\{(.+?)\}\}", source).group(1)
    return job_ok, evaluate(url_expr, {"steps": steps}), retried


class PublishPathTests(unittest.TestCase):
    """Caminos completos del intento 1, guardián y reintento, por workflow."""

    def check(self, *args, **kw):
        return [(name, simulate_publish(text(name), *args, **kw)) for name in ("clima.yml", "rayos.yml")]

    def test_first_attempt_ok(self):
        for _, result in self.check(True, "https://p/", None):
            self.assertEqual(result, (True, "https://p/", False))

    def test_no_deployment_created_retries(self):
        for _, result in self.check(False, "", (200, "")):
            self.assertEqual(result, (True, "https://retry/", True))
        for _, result in self.check(False, "", (200, ""), retry_ok=False):
            self.assertFalse(result[0])

    def test_already_published_is_green_with_url(self):
        # Hallazgo de ChatGPT en #6: el guardián dice «publicado», el reintento
        # se omite y la URL debe salir del intento 1, no quedar vacía.
        for _, result in self.check(False, "https://p/", (200, "succeed")):
            self.assertEqual(result, (True, "https://p/", False))

    def test_final_failure_unknown_or_404_fail_without_retry(self):
        for fetched in ((200, "deployment_cancelled"), (200, "deployment_queued"), (404, None), (None, None)):
            for _, result in self.check(False, "https://p/", fetched):
                self.assertEqual(result[0::2], (False, False))

    def test_evaluator_negative_control(self):
        # La expresión anterior dejaba la URL vacía en el camino «publicado».
        old = ("steps.deployment.outcome == 'success' && steps.deployment.outputs.page_url || "
               "steps.deployment_retry.outputs.page_url")
        ctx = {"steps": {"deployment": {"outcome": "failure", "outputs": {"page_url": "https://p/"}},
                         "comprobar": {"outputs": {"reintentar": "false"}}}}
        self.assertEqual(evaluate(old, ctx), "")
        self.assertEqual(evaluate("steps.comprobar.outputs.reintentar == 'true'", ctx), False)


if __name__ == "__main__":
    unittest.main()
