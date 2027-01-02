"""Simulador de reconstrucciones: una escena ilegible es un hueco, nunca «sin rayos».

Reproduce la observación W2 de la auditoría de ChatGPT (27-dic) sobre datos reales del
20-dic: se marca una escena como ilegible y la cobertura debe quedar incompleta.
"""
import csv
import datetime as dt
import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import glm_alert_simulate as sim  # noqa: E402
from glm_incident_replay import parse_utc  # noqa: E402
from test_glm_alert_runner import policy  # noqa: E402

SOURCE = ROOT / "docs" / "alertas-rayos" / "incidente-2026-12-20"
UNREADABLE_START = "2026-12-20T08:10:00Z"  # 05:10 hora de Uruguay


class UnreadableSceneTests(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        for name in ("scenes.csv", "flashes.csv"):
            shutil.copy(SOURCE / name, self.dir / name)

    def _mark_unreadable(self):
        rows = list(csv.DictReader(open(self.dir / "scenes.csv")))
        hit = [r for r in rows if r["scene_start_utc"] == UNREADABLE_START]
        self.assertEqual(len(hit), 1)
        hit[0]["readable"], hit[0]["flashes_150km"] = "False", ""
        with open(self.dir / "scenes.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        flashes = [r for r in csv.DictReader(open(self.dir / "flashes.csv"))
                   if r["scene_start_utc"] != UNREADABLE_START]
        with open(self.dir / "flashes.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(flashes[0]))
            w.writeheader()
            w.writerows(flashes)

    def _complete_at(self):
        scenes, flashes = sim.load_replay(self.dir)
        start, end = parse_utc("2026-12-20T08:05:00Z"), parse_utc("2026-12-20T08:20:00Z")
        _, _, timeline = sim.simulate(scenes, flashes, policy, start, end, 60)
        return {t["at"][11:16]: t["complete"] for t in timeline}

    def test_original_data_is_complete_around_the_scene(self):
        complete = self._complete_at()
        self.assertTrue(all(complete[m] for m in ("08:12", "08:13", "08:14")))

    def test_unreadable_scene_is_a_gap_not_an_empty_scene(self):
        self._mark_unreadable()
        complete = self._complete_at()
        # Ventana [t-5 min, t-90 s]: la escena 08:10:00-08:10:20 entra entre 08:12 y 08:15.
        for m in ("08:12", "08:13", "08:14", "08:15"):
            self.assertFalse(complete[m], m)
        self.assertTrue(complete["08:16"])
        self.assertTrue(complete["08:09"])

    def test_unreadable_scene_has_no_flash_list(self):
        self._mark_unreadable()
        scenes, flashes = sim.load_replay(self.dir)
        key = next(r["key"] for r in scenes if r["scene_start_utc"] == UNREADABLE_START)
        self.assertNotIn(key, flashes)
        with self.assertRaises(ValueError):
            sim.replay_fetch(flashes)(key)


if __name__ == "__main__":
    unittest.main()
