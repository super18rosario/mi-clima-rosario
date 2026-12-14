"""Flujo git real de clima.yml / rayos.yml bajo un evento workflow_run (sin red).

Reproduce lo que hace actions/checkout v4 (src/ref-helper.ts, v4.4.0) con
GITHUB_REF=refs/heads/main y GITHUB_SHA del evento: fetch superficial
(--depth=1) de «+<sha>:refs/remotes/origin/main» y «checkout -B main». Mientras
la ejecución espera en la cola, Rosario SC empuja commits nuevos a main. Luego
ejecuta los bloques de shell REALES extraídos de los workflows contra un
repositorio «origin» local (bare), con un push concurrente justo antes de guardar.
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows"


def run_block(name, step_name):
    """Texto del bloque «run:» del paso indicado (multilínea o de una línea)."""
    source = (WF / name).read_text(encoding="utf-8")
    step = source.split(f"      - name: {step_name}\n", 1)[1].split("\n      - name: ", 1)[0]
    if "run: |\n" in step:
        body = step.split("run: |\n", 1)[1]
        return "\n".join(line[10:] for line in body.splitlines())
    return step.split("run: ", 1)[1].splitlines()[0]


def git(cwd, *args, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "requiere git y bash")
class WorkflowRunGitFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                    "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        (self.tmp / "gitconfig").write_text("[init]\n\tdefaultBranch = main\n")
        self.origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(self.origin), env=self.env)
        # Repositorio de otro actor (Rosario SC) que empuja a main.
        self.other = self.tmp / "other"
        git(self.tmp, "clone", "-q", str(self.origin), str(self.other), env=self.env)
        (self.other / "data").mkdir()
        (self.other / "scripts").mkdir()
        shutil.copy(ROOT / "scripts" / "sync_weather_updates.py", self.other / "scripts")
        for name in ("latest.json", "rosariosc.json"):
            (self.other / "data" / name).write_text('{"v": 0}\n')
        (self.other / "data" / "lightning.json").write_text(
            '{"schema": 1, "source": "NOAA GOES-19 GLM-L2-LCFA", "generated_at_utc": "2026-12-13T03:17:34Z"}\n')
        self.commit_other("inicial")
        self.commit_other("datos: temperatura Rosario SC [skip ci]", rosariosc=1)
        self.event_sha = git(self.other, "rev-parse", "HEAD", env=self.env)
        # Esperando en la cola: llegan dos lecturas más de Rosario SC.
        self.commit_other("datos: temperatura Rosario SC [skip ci]", rosariosc=2)
        self.commit_other("datos: temperatura Rosario SC [skip ci]", rosariosc=3)
        self.work = self.tmp / "work"

    def commit_other(self, message, rosariosc=None):
        if rosariosc is not None:
            git(self.other, "pull", "-q", "--ff-only", "origin", "main", env=self.env) \
                if git(self.other, "ls-remote", "origin", "main", env=self.env) else None
            (self.other / "data" / "rosariosc.json").write_text(f'{{"v": {rosariosc}}}\n')
        git(self.other, "add", "-A", env=self.env)
        git(self.other, "commit", "-q", "-m", message, env=self.env)
        git(self.other, "push", "-q", "origin", "HEAD:main", env=self.env)

    def checkout_like_actions(self):
        """actions/checkout v4: ref refs/heads/main, commit = GITHUB_SHA, depth 1."""
        self.work.mkdir()
        git(self.work, "init", "-q", env=self.env)
        git(self.work, "remote", "add", "origin", self.origin.as_uri(), env=self.env)
        git(self.work, "-c", "protocol.version=2", "fetch", "--no-tags", "--prune", "--no-recurse-submodules",
            "--depth=1", "origin", f"+{self.event_sha}:refs/remotes/origin/main", env=self.env)
        git(self.work, "checkout", "-q", "--force", "-B", "main", "refs/remotes/origin/main", env=self.env)
        self.assertEqual(git(self.work, "rev-parse", "HEAD", env=self.env), self.event_sha)
        self.assertEqual(git(self.work, "rev-parse", "--is-shallow-repository", env=self.env), "true")

    def bash(self, script, extra_env=None):
        shim = self.tmp / "bin"
        shim.mkdir(exist_ok=True)
        if not (shim / "python").exists():
            (shim / "python").symlink_to(sys.executable)
        env = {**self.env, "PATH": f"{shim}{os.pathsep}{self.env['PATH']}", **(extra_env or {})}
        result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=self.work,
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def reject_next_push_with_concurrent_commit(self):
        """Hook del origin: rechaza el próximo push del workflow y, en ese mismo
        instante, otro actor (Rosario SC) ya publicó: obliga a usar el reintento."""
        self.commit_other("datos: temperatura Rosario SC [skip ci]", rosariosc=5)
        marker = self.tmp / "rechazado"
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text(f"#!/bin/sh\nif [ ! -e '{marker}' ]; then touch '{marker}'; "
                        "echo 'rechazado: main avanzó' >&2; exit 1; fi\nexit 0\n")
        hook.chmod(0o755)
        return marker

    def origin_log(self):
        return git(self.origin, "log", "--format=%s", "main", env=self.env).splitlines()

    def test_clima_sync_save_and_publish_steps(self):
        self.checkout_like_actions()
        self.bash(run_block("clima.yml", "Sincronizar rama antes de recopilar"))
        self.assertEqual(git(self.work, "rev-parse", "HEAD", env=self.env),
                         git(self.origin, "rev-parse", "main", env=self.env), "revalidar ve main actualizado")
        self.assertEqual((self.work / "data/rosariosc.json").read_text(), '{"v": 3}\n')
        # La recopilación cambia el pronóstico; Rosario SC empuja justo antes de guardar.
        (self.work / "data/latest.json").write_text('{"v": "nuevo"}\n')
        self.commit_other("datos: temperatura Rosario SC [skip ci]", rosariosc=4)
        self.bash(run_block("clima.yml", "Guardar histórico"))
        log = self.origin_log()
        self.assertEqual(log[0], "datos: pronóstico diario [skip ci]", log)
        self.assertEqual(log[1], "datos: temperatura Rosario SC [skip ci]")
        # Segunda ronda: el push es rechazado una vez; el bucle real debe reintentar.
        (self.work / "data/latest.json").write_text('{"v": "otra"}\n')
        marker = self.reject_next_push_with_concurrent_commit()
        out = self.bash(run_block("clima.yml", "Guardar histórico"))
        self.assertTrue(marker.exists(), "el primer push fue rechazado")
        self.assertEqual(self.origin_log()[0], "datos: pronóstico diario [skip ci]", out)
        self.bash(run_block("clima.yml", "Usar los datos más recientes del repositorio"))
        self.assertEqual((self.work / "data/rosariosc.json").read_text(), '{"v": 5}\n')
        self.assertEqual((self.work / "data/latest.json").read_text(), '{"v": "otra"}\n')

    def test_rayos_sync_save_and_publish_steps(self):
        self.checkout_like_actions()
        self.bash(run_block("rayos.yml", "Sincronizar rama antes de revalidar"))
        self.assertEqual(git(self.work, "rev-parse", "HEAD", env=self.env),
                         git(self.origin, "rev-parse", "main", env=self.env))
        (self.work / "data/lightning.json").write_text(
            '{"schema": 1, "source": "NOAA GOES-19 GLM-L2-LCFA", '
            '"generated_at_utc": "2026-12-13T19:46:00Z", "status": "ok", "v": "nuevo"}\n')
        self.commit_other("datos: temperatura Rosario SC [skip ci]", rosariosc=4)
        save = run_block("rayos.yml", "Guardar observación").replace("/tmp/mi-clima-observaciones",
                                                                    str(self.tmp / "obs"))
        out = self.bash(save)
        log = self.origin_log()
        self.assertEqual(log[0], "datos: rayos observados por GOES-19 [skip ci]", out + "\n".join(log))
        # Push rechazado una vez: el bucle real re-sincroniza y reintenta.
        (self.work / "data/lightning.json").write_text(
            '{"schema": 1, "source": "NOAA GOES-19 GLM-L2-LCFA", '
            '"generated_at_utc": "2026-12-13T19:50:00Z", "status": "ok", "v": "otra"}\n')
        marker = self.reject_next_push_with_concurrent_commit()
        out = self.bash(save)
        self.assertTrue(marker.exists())
        self.assertEqual(self.origin_log()[0], "datos: rayos observados por GOES-19 [skip ci]", out)
        self.bash(run_block("rayos.yml", "Usar los datos más recientes del repositorio"))
        self.assertEqual((self.work / "data/rosariosc.json").read_text(), '{"v": 5}\n')
        self.assertIn('"v": "otra"', (self.work / "data/lightning.json").read_text())


if __name__ == "__main__":
    unittest.main()
