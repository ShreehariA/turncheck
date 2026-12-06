"""The compare mode of replay/replay.py: three ways of handling the same saved turns. No model needed."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from replay.replay import (ask_sources, cohen_kappa, count_conditions, label_confidence, mcnemar_exact, paired,
                           read_author_labels, turn_facts)

ROOT = Path(__file__).resolve().parent.parent


def saved(meant, did, label, p=0.99, wording=False, text="a turn"):
    """One turn as a saved run logs it: what was meant, what TurnCheck did, and both readings."""
    return {"meant": meant, "steps": [{"did": did, "wording_says_question": wording, "action": {"turn": text},
                                       "calls": [{"purpose": "label", "label": label, "p": p, "ms": 200}]}]}


def counts(*turns):
    return count_conditions([turn_facts(turn) for turn in turns])


class ThreeConditions(unittest.TestCase):
    def test_a_question_the_model_reads_as_an_answer(self):
        c = counts(saved("question", "ask", "answer"))  # the wording disagreed, so TurnCheck asked
        self.assertEqual(c["fixed script"]["questions recorded as answers"], 1)
        self.assertEqual(c["model alone"]["questions recorded as answers"], 1)
        self.assertEqual(c["TurnCheck"]["questions recorded as answers"], 0)
        self.assertEqual(c["TurnCheck"]["turns asked about (one tap each)"], 1)

    def test_a_question_the_model_reads_as_thinking_aloud(self):
        c = counts(saved("question", "wait", "unfinished"))
        self.assertEqual(c["fixed script"]["questions recorded as answers"], 1)
        self.assertEqual(c["model alone"]["questions met with silence"], 1)
        self.assertEqual(c["TurnCheck"]["questions met with silence"], 1)

    def test_thinking_aloud_is_recorded_only_by_the_fixed_script(self):
        c = counts(saved("thinking", "wait", "unfinished"))
        self.assertEqual(c["fixed script"]["thinking aloud recorded as an answer"], 1)
        self.assertEqual(c["model alone"]["handled as meant"], 1)
        self.assertEqual(c["TurnCheck"]["handled as meant"], 1)

    def test_an_answer_worded_like_a_question_costs_a_tap_only_in_turncheck(self):
        c = counts(saved("answer", "ask", "answer"))
        self.assertEqual(c["fixed script"]["handled as meant"], 1)
        self.assertEqual(c["model alone"]["handled as meant"], 1)
        self.assertEqual(c["TurnCheck"]["turns asked about (one tap each)"], 1)
        self.assertEqual(c["TurnCheck"]["answers treated as questions"], 0)

    def test_an_answer_plus_check_that_is_recorded_loses_its_check(self):
        c = counts(saved("unsure", "record", "answer"))
        for condition in ("fixed script", "model alone", "TurnCheck"):
            self.assertEqual(c[condition]["answer-plus-check recorded as a plain answer"], 1, condition)

    def test_turncheck_matches_the_saved_run_summaries(self):
        for stem in ("2026-11-15-dev-turns", "2026-11-15-stress-turns"):
            facts = [turn_facts(turn) for turn in json.loads((ROOT / "results" / f"{stem}.json").read_text())]
            summary = (ROOT / "results" / f"{stem}.txt").read_text()
            stated = int(re.search(r"Handled as meant: (\d+) of", summary).group(1))
            self.assertEqual(count_conditions(facts)["TurnCheck"]["handled as meant"], stated, stem)


class TurnByTurn(unittest.TestCase):
    def test_mcnemar_exact(self):
        self.assertEqual(mcnemar_exact(4, 0), 0.125)        # 2 x (1/2)^4
        self.assertEqual(mcnemar_exact(0, 4), 0.125)
        self.assertEqual(mcnemar_exact(0, 0), 1.0)          # no turn handled differently: no evidence either way
        self.assertEqual(mcnemar_exact(3, 3), 1.0)
        self.assertAlmostEqual(mcnemar_exact(10, 2), 2 * (1 + 12 + 66) / 2 ** 12)

    def test_paired_counts_only_the_turns_handled_differently(self):
        part = [turn_facts(t) for t in (saved("question", "ask", "answer", wording=True),   # model alone misses it
                                        saved("question", "record", "answer"),             # both miss it
                                        saved("answer", "record", "answer"))]
        pair = paired(part, "questions recorded as answers")
        self.assertEqual((pair["model alone only"], pair["TurnCheck only"]), (1, 0))
        self.assertEqual(pair["p"], 1.0)

    def test_an_ask_is_not_counted_as_handled_wrongly(self):
        part = [turn_facts(saved("question", "ask", "answer", wording=True))]
        pair = paired(part, "handled wrongly without asking")
        self.assertEqual((pair["model alone only"], pair["TurnCheck only"]), (1, 0))

    def test_label_confidence_splits_right_and_wrong_and_leaves_out_unsure(self):
        part = [turn_facts(t) for t in (saved("question", "clarify", "question", p=1.0),
                                        saved("question", "record", "answer", p=0.97),
                                        saved("unsure", "record", "answer", p=0.5))]
        sure = label_confidence(part)
        self.assertEqual((sure["right"]["n"], sure["right"]["median"]), (1, 1.0))
        self.assertEqual((sure["wrong"]["n"], sure["wrong"]["median"], sure["wrong"]["at_least_0_95"]), (1, 0.97, 1))

    def test_asks_come_from_readings_that_disagree(self):
        part = [turn_facts(t) for t in (saved("answer", "ask", "answer", wording=True),
                                        saved("question", "ask", "question", wording=False),
                                        saved("answer", "record", "answer"))]
        self.assertEqual(ask_sources(part), {"asks": 2, "readings_disagreed": 2})

    def test_the_saved_runs_turn_by_turn(self):
        part = [turn_facts(turn) for stem in ("2026-11-15-dev-turns", "2026-11-15-stress-turns")
                for turn in json.loads((ROOT / "results" / f"{stem}.json").read_text())]
        pair = paired(part, "questions recorded as answers")
        self.assertEqual((pair["model alone only"], pair["TurnCheck only"], pair["p"]), (4, 0, 0.125))


class AuthorLabels(unittest.TestCase):
    def test_kappa(self):
        self.assertEqual(cohen_kappa([("question", "question"), ("answer", "answer")]), 1.0)
        # observed 3/4; chance 1/2 x 1/4 + 1/2 x 3/4 = 1/2; kappa (3/4 - 1/2) / (1 - 1/2) = 1/2
        self.assertEqual(cohen_kappa([("q", "q"), ("q", "a"), ("a", "a"), ("a", "a")]), 0.5)

    def test_labels_replace_what_was_meant_and_cant_tell_is_left_out(self):
        part = [turn_facts(saved("answer", "record", "answer", text="one")),
                turn_facts(saved("question", "ask", "answer", wording=True, text="two"))]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "labels.json"
            path.write_text(json.dumps({"turns": [
                {"set": "dev-turns", "index": 1, "turn": "one", "label": "question"},
                {"set": "dev-turns", "index": 2, "turn": "two", "label": "cant_tell"}]}))
            relabelled, pairs, cant_tell = read_author_labels(path, [("dev-turns", None, part)])
        self.assertEqual(pairs, [("answer", "question")])
        self.assertEqual(cant_tell, 1)
        mine = dict(relabelled)["all"]
        self.assertEqual(count_conditions(mine)["model alone"]["questions recorded as answers"], 1)


if __name__ == "__main__":
    unittest.main()
