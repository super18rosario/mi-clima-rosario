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


VERIFY_IF = ("steps.deployment.outcome == 'success' || steps.deployment_retry.outcome == 'success' || "
             "steps.comprobar.outputs.publicado == 'true'")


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
                verify = steps[-1]
                self.assertIn("id: verificar", verify)
                verify_ms = int(re.search(r"timeout-minutes:\s*(\d+)", verify).group(1)) * 60000
                self.assertLess(total_ms + verify_ms + 5 * 60000, job_minutes * 60000,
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
                # Tras la publicación solo queda la verificación de lo servido.
                self.assertIs(steps[-2], retry)
                self.assertIn("python scripts/pages_publish_check.py _publish", verify)
                self.assertIn("PAGE_URL: ${{ steps.deployment_retry.outputs.page_url || "
                              "steps.deployment.outputs.page_url }}", verify)
                self.assertNotRegex(verify, r"(?m)^\s+continue-on-error:", "un sitio dañado debe fallar")
                # Control previo: después de guardar los datos y antes de subir.
                ids = [re.search(r"(?m)^\s+id: (\S+)", st).group(1) if re.search(r"(?m)^\s+id: (\S+)", st)
                       else st.split("\n", 1)[0] for st in steps]
                previo = ids.index("previo")
                self.assertEqual(steps[previo + 1].split("\n", 1)[0], "      - name: Configurar Pages")
                self.assertTrue(any("git push origin HEAD:main" in st for st in steps[:previo]),
                                "los datos se guardan antes del control previo")
                self.assertIn("python scripts/pages_retry_guard.py previo", steps[previo])
                self.assertNotRegex(steps[previo], r"(?m)^\s+continue-on-error:")
                for st in steps[previo + 1:previo + 4]:
                    self.assertIn("steps.previo.outputs.publicar == 'true'", st)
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
                                                         "steps.comprobar.outputs.reintentar == 'true'",
                                                         VERIFY_IF),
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


def run_guard(argv, fetched):
    """Ejecuta el main() real de pages_retry_guard con la API simulada."""
    import io
    import os
    import sys
    import tempfile
    from unittest.mock import patch
    sys.path.insert(0, str(WF.parents[1] / "scripts"))
    import pages_retry_guard as guard
    with tempfile.TemporaryDirectory() as d:
        out = pathlib.Path(d) / "out"
        env = {"GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "s", "GITHUB_TOKEN": "t", "GITHUB_OUTPUT": str(out)}
        with patch.dict(os.environ, env), patch.object(guard, "fetch_status", return_value=fetched), \
                patch("sys.stdout", new=io.StringIO()):
            code = guard.main(argv)
        outputs = dict(line.split("=", 1) for line in out.read_text().split())
    return {"outcome": "success" if code == 0 else "failure", "outputs": outputs}


def simulate_publish(source, pages_api, sha="s", first="succeed", retry="succeed", served="igual",
                     api_override=None):
    """Simula la fase de publicación de un workflow con la cola tomada y los
    datos ya guardados, usando las condiciones «if:» reales del YAML, el
    guardián real y una API de Pages compartida (pages_api: SHA → estado).

    first/retry: «succeed», un estado final de error, o «sin_despliegue»
    (falla antes de crear despliegue, p. ej. «No artifacts named github-pages»).
    served: lo que encontraría la verificación posterior («igual» o «corrupto»).
    Devuelve dict con: verde, url, desplegó, reintentó, verificó."""
    job = {s.split("\n", 1)[0]: s for s in steps_of(source)}
    by_id = {re.search(r"(?m)^\s+id: (\S+)", s).group(1): s for s in job.values()
             if re.search(r"(?m)^\s+id: (\S+)", s)}
    cond = lambda step: re.search(r"(?m)^\s+if:\s*(.+)$", step).group(1)
    steps = {"revalidar": {"outcome": "success", "outputs": {"continuar": "true"}}}
    ctx = {"steps": steps}
    api = lambda: api_override or (200, pages_api.get(sha, ""))
    green, deployed = True, False

    def deploy(step_id, result):
        nonlocal deployed
        deployed = True
        if result == "sin_despliegue":
            steps[step_id] = {"outcome": "failure", "outputs": {}}
            return
        if result == "succeed_sin_confirmar":   # la API dice «succeed», la acción falló al verificar
            pages_api[sha] = "succeed"
            steps[step_id] = {"outcome": "failure", "outputs": {"page_url": "https://p/"}}
            return
        pages_api[sha] = result
        steps[step_id] = {"outcome": "success" if result == "succeed" else "failure",
                          "outputs": {"page_url": "https://p/"}}

    if evaluate(cond(by_id["previo"]), ctx):
        steps["previo"] = run_guard(["x", "previo"], api())
        green = steps["previo"]["outcome"] == "success"
    if green and evaluate(cond(job["      - name: Configurar Pages"]), ctx) \
            and evaluate(cond(job["      - name: Subir página"]), ctx) \
            and evaluate(cond(by_id["deployment"]), ctx):
        deploy("deployment", first)          # continue-on-error: no tumba el trabajo
    if green and evaluate(cond(by_id["comprobar"]), ctx):
        steps["comprobar"] = run_guard(["x"], api())
        green = steps["comprobar"]["outcome"] == "success"
    retried = bool(green and evaluate(cond(by_id["deployment_retry"]), ctx))
    if retried:
        deploy("deployment_retry", retry)
        green = steps["deployment_retry"]["outcome"] == "success"
    verified = bool(green and evaluate(cond(by_id["verificar"]), ctx))
    if verified:
        green = served == "igual"
    url = evaluate(re.search(r"url: \$\{\{(.+?)\}\}", source).group(1), ctx)
    return {"verde": green, "url": url, "desplegó": deployed, "reintentó": retried, "verificó": verified}


class PublishPathTests(unittest.TestCase):
    """Caminos completos: control previo, intento 1, guardián, reintento y verificación."""

    def check(self, pages_api=None, **kw):
        return [simulate_publish(text(name), dict(pages_api or {}), **kw) for name in ("clima.yml", "rayos.yml")]

    def test_first_attempt_ok_is_verified(self):
        for r in self.check():
            self.assertEqual(r, {"verde": True, "url": "https://p/", "desplegó": True,
                                 "reintentó": False, "verificó": True})

    def test_success_that_serves_empty_files_fails_explicitly(self):
        # 13-dic: deploy-pages informó éxito y Pages sirvió archivos de 0 bytes.
        for r in self.check(served="corrupto"):
            self.assertEqual((r["verde"], r["verificó"]), (False, True))

    def test_no_deployment_created_retries_and_verifies(self):
        for r in self.check(first="sin_despliegue"):
            self.assertEqual((r["verde"], r["reintentó"], r["verificó"], r["url"]), (True, True, True, "https://p/"))
        for r in self.check(first="sin_despliegue", retry="deployment_failed"):
            self.assertEqual((r["verde"], r["verificó"]), (False, False))

    def test_final_failure_is_not_retried_with_same_sha(self):
        for status in ("deployment_failed", "deployment_cancelled"):
            for r in self.check(first=status):
                self.assertEqual((r["verde"], r["reintentó"], r["verificó"]), (False, False, False))

    def test_unknown_api_answer_stops_before_publishing(self):
        for fetched in ((404, None), (None, None), (500, None)):
            for r in self.check(api_override=fetched):
                self.assertEqual((r["verde"], r["desplegó"]), (False, False))

    def test_two_workflows_same_sha_after_previous_failure(self):
        # Reproduce el 13-dic: rayos y clima del mismo push (mismo SHA). rayos
        # termina en «deployment_failed»; clima, ya en la cola, NO debe volver a
        # desplegar ese SHA (entonces quedó «exitoso» con archivos de 0 bytes).
        api = {}
        rayos = simulate_publish(text("rayos.yml"), api, sha="ec0e1f1", first="deployment_failed")
        self.assertEqual((rayos["verde"], rayos["desplegó"], rayos["reintentó"]), (False, True, False))
        self.assertEqual(api, {"ec0e1f1": "deployment_failed"})
        clima = simulate_publish(text("clima.yml"), api, sha="ec0e1f1", first="succeed", served="corrupto")
        self.assertEqual((clima["verde"], clima["desplegó"], clima["verificó"]), (True, False, False))
        self.assertEqual(api, {"ec0e1f1": "deployment_failed"}, "no se creó un segundo despliegue")
        # La siguiente ejecución, con otro SHA, publica normalmente.
        siguiente = simulate_publish(text("clima.yml"), api, sha="e36ff23")
        self.assertEqual((siguiente["verde"], siguiente["desplegó"], siguiente["verificó"]), (True, True, True))

    def test_same_sha_after_success_is_not_redeployed(self):
        api = {}
        first = simulate_publish(text("rayos.yml"), api, sha="abc")
        second = simulate_publish(text("clima.yml"), api, sha="abc")
        self.assertEqual((first["desplegó"], second["desplegó"], second["verde"]), (True, False, True))

    def test_negative_control_without_previous_check(self):
        # Sin el paso «previo», el segundo workflow habría desplegado el mismo SHA.
        source = text("clima.yml").replace(" && steps.previo.outputs.publicar == 'true'", "")
        api = {"ec0e1f1": "deployment_failed"}
        r = simulate_publish(source, api, sha="ec0e1f1", served="corrupto")
        self.assertTrue(r["desplegó"])
        self.assertEqual(api["ec0e1f1"], "succeed")

    def test_already_published_is_green_with_url_and_verified(self):
        # El guardián del reintento encuentra «succeed»: no reintenta, la URL
        # sale del intento 1 y la página igual se verifica.
        for r in self.check(first="succeed_sin_confirmar"):
            self.assertEqual(r, {"verde": True, "url": "https://p/", "desplegó": True,
                                 "reintentó": False, "verificó": True})
        for r in self.check(first="succeed_sin_confirmar", served="corrupto"):
            self.assertFalse(r["verde"])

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
