"""Per-stage timing: each stage visit records start, end and agent seconds; show and the API aggregate it.

Run: python3 -m unittest discover -s CodeFactory/tests -v
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from cf import agents, api, paths, report, state  # noqa: E402


class StageTiming(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self._saved = (paths.JOBS, paths.INDEX, paths.BOARD)
        paths.JOBS, paths.INDEX, paths.BOARD = root / "jobs", root / "index.json", root / "board.md"
        cfg = {"github": {"priority_labels": {}}, "max_rounds": 3}
        self.st = state.new_state("issue-1", 1, "t", "", [], cfg, 1)
        state.save_state(self.st)

    def tearDown(self):
        paths.JOBS, paths.INDEX, paths.BOARD = self._saved
        self.tmp.cleanup()

    def move(self, to):
        with mock.patch("cf.notify.transitioned"):
            state.set_state(self.st, to, "x", force=True)

    def test_transitions_open_and_close_visits(self):
        self.move("INTAKE")
        self.move("SPEC")
        visits = state.load_state("issue-1")["stages"]
        self.assertEqual([v["stage"] for v in visits], ["QUEUED", "INTAKE", "SPEC"])
        self.assertTrue(visits[0]["ended_at"] and visits[1]["ended_at"])
        self.assertIsNone(visits[2]["ended_at"])

    def test_agent_seconds_go_to_the_open_visit(self):
        self.move("INTAKE")
        state.add_agent_seconds("issue-1", 12.5)
        state.add_agent_seconds("issue-1", 7.5)
        self.assertEqual(state.load_state("issue-1")["stages"][-1]["agent_s"], 20.0)

    def test_legacy_record_without_stages_still_loads_and_summarises(self):
        st = state.load_state("issue-1")
        st.pop("stages", None)
        self.assertEqual(state.stage_timing(st), [])
        state.add_agent_seconds("issue-1", 5)  # creates a visit lazily
        self.assertEqual(state.load_state("issue-1")["stages"][-1]["agent_s"], 5)

    def test_aggregate_wall_agent_idle(self):
        st = {"state": "SPEC", "stages": [
            {"stage": "BUILD", "started_at": "2026-01-01T00:00:00Z", "ended_at": "2026-01-01T00:10:00Z", "agent_s": 400},
            {"stage": "BUILD", "started_at": "2026-01-01T00:20:00Z", "ended_at": "2026-01-01T00:25:00Z", "agent_s": 100},
            {"stage": "REVIEW", "started_at": "2026-01-01T00:25:00Z", "ended_at": "2026-01-01T00:26:00Z", "agent_s": 90}]}
        rows = {r["stage"]: r for r in state.stage_timing(st)}
        self.assertEqual((rows["BUILD"]["wall_s"], rows["BUILD"]["agent_s"], rows["BUILD"]["idle_s"]), (900, 500, 400))
        self.assertEqual(rows["REVIEW"]["idle_s"], 0)  # never negative

    def test_show_prints_the_table_and_api_exposes_it(self):
        self.move("INTAKE")
        state.add_agent_seconds("issue-1", 3)
        text = report.show("issue-1")
        self.assertIn("stage", text)
        self.assertIn("wall", text)
        self.assertIn("INTAKE", text)
        self.assertNotIn('"stages"', text)
        view = api.job_view(state.load_state("issue-1"), {"reviewers": {"defaults": [], "catalog": {}, "always": []}})
        self.assertIn("timing", view)
        self.assertEqual(view["timing"][-1]["stage"], "INTAKE")

    def test_run_agent_records_time_in_run_watched(self):
        self.move("INTAKE")
        cfg = {"runner": {"command": "python3"}, "self_heal": {}, "fail_fast": {"enabled": False}}
        ticks = iter([100.0, 142.0])
        with mock.patch.object(agents.watchdog, "run_watched", return_value=(0, "")), \
                mock.patch.object(agents.time, "monotonic", lambda: next(ticks)):
            agents.run_agent("p", "m", None, Path(self.tmp.name) / "l.log", cfg, False,
                             watch={"job_dir": state.job_dir("issue-1")}, job_dir=state.job_dir("issue-1"))
        self.assertEqual(state.load_state("issue-1")["stages"][-1]["agent_s"], 42.0)


if __name__ == "__main__":
    unittest.main()
