"""`rounds` sets one job's total round budget: refused below the rounds already used, recorded in history."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_factory import Base  # noqa: E402

from cf import lifecycle, state  # noqa: E402
from cf.util import FactoryError  # noqa: E402


class RoundLimit(Base):
    def setUp(self):
        super().setUp()
        st = state.new_state("issue-7", 7, "t", "", ["factory"], self.cfg, 1)
        st.update(state="BUILD", round=4, round_limit=5)
        state.save_state(st)

    def test_sets_the_total_budget_and_records_it(self):
        lifecycle.set_round_limit("issue-7", 11)
        st = state.load_state("issue-7")
        self.assertEqual(st["round_limit"], 11)
        self.assertIn("round limit 5 -> 11", st["history"][-1]["note"])

    def test_refuses_a_limit_below_the_rounds_used(self):
        with self.assertRaises(FactoryError):
            lifecycle.set_round_limit("issue-7", 3)
        self.assertEqual(state.load_state("issue-7")["round_limit"], 5)

    def test_refuses_an_absurd_limit(self):
        with self.assertRaises(FactoryError):
            lifecycle.set_round_limit("issue-7", 500)

    def test_lowering_is_said_out_loud(self):
        lifecycle.set_round_limit("issue-7", 11)
        self.assertIn("lowered", lifecycle.set_round_limit("issue-7", 8))

    def test_show_prints_round_of_limit(self):
        from cf import report
        self.assertIn("round 4 of 5", report.show("issue-7"))


if __name__ == "__main__":
    unittest.main()
