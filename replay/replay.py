"""Replay scripted turns, or a scripted interview, through the same controller the screen uses.

    python3 replay/replay.py turns replay/dev-turns.tsv
        Reads each turn on its own, at its question. Writes one line per turn and a
        summary to results/, so every decision can be checked by hand.
        Each line of the file:  question number | answer, question, thinking or unsure | the turn
        A question may add a fourth part: the sheet entry it should get (or none).

    python3 replay/replay.py interview replay/storyboard-interview.json
        Runs the listed actions in order and saves every step and screen to
        results/traces/. View a step at http://localhost:8000/?trace=NAME&step=N

    python3 replay/replay.py compare results/2026-11-15-dev-turns.json results/2026-11-15-stress-turns.json
        Sets three ways of handling the same turns side by side, using only what saved runs
        logged: a fixed script that records every turn, the model's label alone, and TurnCheck.
        Also compares the model alone and TurnCheck turn by turn, the model's confidence when it
        was right and wrong, and what each ask came from. Add --labels FILE to score the turns
        against the author's blind labels as well. Writes to results/. No model is needed.

turns and interview need Ollama running with the model (default qwen2.5:7b).
"""
import argparse
import json
import math
import re
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from turncheck.controller import Interview, apply  # noqa: E402
from turncheck.readings import OllamaReader  # noqa: E402

MEANT = ("answer", "question", "thinking", "unsure")
TREATED_AS = {"record": "answer", "clarify": "question", "decline": "question", "wait": "thinking", "ask": "unsure"}
MODEL_LABEL = {"answer": "answer", "question": "question", "thinking": "unfinished"}


def read_turns(path):
    turns = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) not in (3, 4) or not parts[0].isdigit() or parts[1] not in MEANT or not parts[2]:
            sys.exit(f"{path.name} line {number}: expected  question number | {' / '.join(MEANT)} | the turn")
        turns.append((int(parts[0]), parts[1], parts[2], parts[3] if len(parts) == 4 else None))
    return turns


def verdict(meant, treated):
    if treated == meant:
        return "ok"
    if treated == "unsure":
        return "asked"
    if meant == "question" and treated == "answer":
        return "MISS"
    if meant == "answer" and treated == "question":
        return "FALSE ALARM"
    return "other"


def fresh_path(folder, stem, suffix):
    """Never overwrite an earlier run: a second run on the same day gets -run2, and so on."""
    path, run = folder / f"{stem}{suffix}", 1
    while path.exists():
        run += 1
        path = folder / f"{stem}-run{run}{suffix}"
    return path


def replay_turns(path, script, script_name, reader):
    turns, rows, saved = read_turns(path), [], []
    if not turns:
        sys.exit(f"{path.name} has no turns yet.")
    for question, meant, text, wanted in turns:
        interview = Interview(script, reader, start_at=question)
        interview.start()
        entry = apply(interview, {"turn": text})["trace"][0]
        label_call = entry["calls"][0]
        treated = TREATED_AS[entry["did"]]
        steps, tap = [entry], ""
        # A question that was not treated as one: make the single tap the candidate would make, to see the reply.
        if meant == "question" and treated == "unsure":
            tap, steps = "A question", steps + apply(interview, {"choose": "question"})["trace"]
        elif meant == "question" and treated in ("thinking", "answer"):
            tap, steps = "That was a question", steps + apply(interview, {"correct": "last", "to": "question"})["trace"]
        picks = [call["entry"] or "none" for step in steps for call in step["calls"] if call["purpose"] == "entry"]
        rows.append({"question": question, "meant": meant, "text": entry["action"]["turn"], "did": entry["did"],
                     "treated": treated, "verdict": verdict(meant, treated), "label": label_call["label"],
                     "p": label_call["p"], "wording": entry["wording_says_question"],
                     "entry": picks[-1] if picks else None, "tap": tap, "wanted": wanted,
                     "seconds": sum(call["ms"] for call in entry["calls"]) / 1000,
                     "label_seconds": label_call["ms"] / 1000})
        saved.append({"question": question, "meant": meant, "wanted_entry": wanted, "steps": steps})

    lines = [f"{len(rows)} turns from {path.name} · model {reader.model} · script {script_name} · "
             f"{time.strftime('%Y-%m-%d %H:%M')}", "Question marks are removed before reading, as a transcript may not have them.", ""]
    for row in rows:
        did = row["did"] + (f" {row['entry']}" if row["treated"] == "question" else "")
        p = "p=?" if row["p"] is None else f"p={row['p']:.2f}"
        lines.append(f"{row['verdict']:11} | Q{row['question']} meant {row['meant']:8} | did {did:16} | "
                     f"model {str(row['label']):10} {p} | wording {'question' if row['wording'] else '-':8} | "
                     f"{row['seconds']:.2f}s | {row['text']}")

    count = lambda test: sum(1 for row in rows if test(row))
    lines += ["", f"Handled as meant: {count(lambda r: r['verdict'] == 'ok')} of {len(rows)}"]
    lines.append("  " + " · ".join(
        f"{meant} {count(lambda r: r['meant'] == meant and r['verdict'] == 'ok')}/{count(lambda r: r['meant'] == meant)}"
        for meant in MEANT if count(lambda r: r["meant"] == meant)))
    lines.append("Not as meant:")
    lines.append(f"  asked instead (one extra tap; the candidate decides): {count(lambda r: r['verdict'] == 'asked')}")
    lines.append(f"  MISS (a question recorded as an answer): {count(lambda r: r['verdict'] == 'MISS')}")
    lines.append(f"  FALSE ALARM (an answer treated as a question): {count(lambda r: r['verdict'] == 'FALSE ALARM')}")
    for row in rows:
        if row["verdict"] == "other":
            lines.append(f"  other: meant {row['meant']}, treated as {row['treated']}: {row['text']}")
    lines.append(f"A fixed script would have recorded all {count(lambda r: r['meant'] == 'question')} question turns "
                 f"and {count(lambda r: r['meant'] == 'thinking')} thinking turns as answers.")

    clear = [row for row in rows if row["meant"] in MODEL_LABEL and row["label"]]
    wrong = [row for row in clear if row["label"] != MODEL_LABEL[row["meant"]]]
    sure = [row for row in clear if row["p"] is not None and row["p"] >= 0.95]
    lines += ["", f"The model alone, against what was meant (unsure turns left out): "
                  f"{len(clear) - len(wrong)} of {len(clear)} labels right"]
    lines.append(f"Its probability for its own label was 0.95 or higher on {len(sure)} of {len(clear)} turns"
                 + (f"; on the {len(wrong)} it got wrong: " + ", ".join("?" if r["p"] is None else f"{r['p']:.2f}" for r in wrong)
                    if wrong else ""))
    label_times = [row["label_seconds"] for row in rows]
    lines.append(f"Label call: median {statistics.median(label_times):.2f}s, slowest {max(label_times):.2f}s. "
                 f"A turn read as a question needs a second call.")
    questions = [row for row in rows if row["entry"]]
    if questions:
        named = [row for row in questions if row["wanted"]]
        lines += ["", "Sheet entry given to each question (check these by hand). Where one tap was needed first, it is shown."]
        if named:
            lines.append(f"Entry as the file expects: {sum(row['entry'] == row['wanted'] for row in named)} of {len(named)} "
                         f"questions that name one")
        for row in questions:
            mark = "" if not row["wanted"] else ("ok " if row["entry"] == row["wanted"] else f"NO, expected {row['wanted']} ")
            lines.append(f"  Q{row['question']} {row['entry']:9} {mark:22}| {row['text']}"
                         + (f"   [after tapping '{row['tap']}']" if row["tap"] else ""))

    out = fresh_path(ROOT / "results", f"{time.strftime('%Y-%m-%d')}-{path.stem}", ".txt")
    out.write_text("\n".join(lines) + "\n")
    out.with_suffix(".json").write_text(json.dumps(saved, indent=1, ensure_ascii=False))
    print("\n".join(lines))
    print(f"\nSaved to {out.relative_to(ROOT)} (and .json with what was sent to the model and what came back)")


def replay_interview(path, script, script_name, reader):
    plan = json.loads(path.read_text())
    interview = Interview(script, reader, start_at=plan.get("start_at", 1))
    steps = [apply(interview, {"open": True}), apply(interview, {"start": True})]  # the start screen, then question 1
    steps += [apply(interview, action) for action in plan["actions"]]
    for number, step in enumerate(steps):
        for entry in step["trace"]:
            print(f"step {number}: {entry['action']}  ->  {entry['edge']}  ->  {entry['did']}")
    out = ROOT / "results" / "traces" / path.name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"name": path.stem, "about": plan.get("about", ""), "script": script_name,
                               "model": reader.model, "start_at": plan.get("start_at", 1),
                               "made": time.strftime("%Y-%m-%d"), "steps": steps}, indent=1, ensure_ascii=False))
    print(f"Saved to {out.relative_to(ROOT)}: view a step at http://localhost:8000/?trace={path.stem}&step=N")


# compare: three ways of handling the same turn, worked out from what a saved run logged.
CONDITIONS = ("fixed script", "model alone", "TurnCheck")
FROM_LABEL = {label: meant for meant, label in MODEL_LABEL.items()}  # the model's label, as what it would treat the turn as
MEASURES = {  # name: (the turns it is out of, or None for all turns; whether one turn counts)
    "handled as meant": (None, lambda meant, treated: verdict(meant, treated) == "ok"),
    "questions recorded as answers": ("question", lambda meant, treated: treated == "answer"),
    "questions met with silence": ("question", lambda meant, treated: treated == "thinking"),
    "thinking aloud recorded as an answer": ("thinking", lambda meant, treated: treated == "answer"),
    "answers treated as questions": ("answer", lambda meant, treated: treated == "question"),
    "answer-plus-check recorded as a plain answer": ("unsure", lambda meant, treated: treated == "answer"),
    "turns asked about (one tap each)": (None, lambda meant, treated: treated == "unsure"),
}


def turn_facts(saved):
    """What a saved run logged for one turn: what was meant, what TurnCheck did, both readings, the call times."""
    first = saved["steps"][0]
    calls = first["calls"]
    p = calls[0].get("p")
    return {"meant": saved["meant"], "did": first["did"], "label": calls[0]["label"], "label_ms": calls[0]["ms"],
            "label_p": None if p in (None, "None", "") else float(p),
            "wording": bool(first.get("wording_says_question")), "turn": first["action"].get("turn"),
            "entry_ms": next((call["ms"] for call in calls if call["purpose"] == "entry"), None)}


def treated_by(condition, facts):
    if condition == "fixed script":
        return "answer"                          # every turn is recorded
    if condition == "model alone":
        return FROM_LABEL.get(facts["label"])    # None when the model gave no label
    return TREATED_AS[facts["did"]]              # TurnCheck: what the run actually did


def count_conditions(all_facts):
    counts = {condition: dict.fromkeys(MEASURES, 0) for condition in CONDITIONS}
    for facts in all_facts:
        for condition in CONDITIONS:
            treated = treated_by(condition, facts)
            for name, (out_of, counts_turn) in MEASURES.items():
                if (out_of is None or facts["meant"] == out_of) and counts_turn(facts["meant"], treated):
                    counts[condition][name] += 1
    return counts


def mcnemar_exact(only_first, only_second):
    """Two-sided exact McNemar test on the turns two ways handled differently: how likely a split at least
    this uneven would be if neither way were better. Turns both handled alike tell nothing, so they are left out."""
    n = only_first + only_second
    if n == 0:
        return 1.0
    return min(1.0, 2 * sum(math.comb(n, k) for k in range(min(only_first, only_second) + 1)) / 2 ** n)


def cohen_kappa(pairs):
    """Agreement between two labellers beyond what chance would give: 1 is perfect, 0 is no better than chance."""
    n = len(pairs)
    if not n:
        return None
    observed = sum(first == second for first, second in pairs) / n
    kinds = {first for first, _ in pairs} | {second for _, second in pairs}
    chance = sum(sum(first == kind for first, _ in pairs) / n * sum(second == kind for _, second in pairs) / n
                 for kind in kinds)
    return 1.0 if chance == 1 else (observed - chance) / (1 - chance)


PAIRED = {  # turn by turn, model alone against TurnCheck: (the turns it is out of, or None; whether one turn counts)
    "questions recorded as answers": MEASURES["questions recorded as answers"],
    "handled wrongly without asking": (None, lambda meant, treated: verdict(meant, treated) not in ("ok", "asked")),
}


def paired(part, measure):
    out_of, counts_turn = PAIRED[measure]
    alone_only = turncheck_only = 0
    for facts in part:
        if out_of is None or facts["meant"] == out_of:
            alone = counts_turn(facts["meant"], treated_by("model alone", facts))
            check = counts_turn(facts["meant"], treated_by("TurnCheck", facts))
            alone_only += alone and not check
            turncheck_only += check and not alone
    return {"model alone only": alone_only, "TurnCheck only": turncheck_only,
            "p": mcnemar_exact(alone_only, turncheck_only)}


def label_confidence(part):
    """The model's probability for its own label on the turns it got right and wrong.
    Answer-plus-check turns are left out: the model has no label for them."""
    right, wrong = [], []
    for facts in part:
        if facts["meant"] in MODEL_LABEL and facts["label"] and facts["label_p"] is not None:
            (right if facts["label"] == MODEL_LABEL[facts["meant"]] else wrong).append(facts["label_p"])
    return {kind: {"n": len(ps), "median": statistics.median(ps) if ps else None,
                   "at_least_0_95": sum(p >= 0.95 for p in ps)} for kind, ps in (("right", right), ("wrong", wrong))}


def ask_sources(part):
    """TurnCheck asks when its two readings disagree: the model's label says question and the wording does not, or the
    other way round. Counts the asks that came that way."""
    asks = [facts for facts in part if treated_by("TurnCheck", facts) == "unsure"]
    return {"asks": len(asks),
            "readings_disagreed": sum(1 for facts in asks if (facts["label"] == "question") != facts["wording"])}


def meant_counts(part):
    return {kind: sum(1 for facts in part if facts["meant"] == kind) for kind in MEANT}


def table_lines(part):
    meant, counts = meant_counts(part), count_conditions(part)
    lines = [f"  {'':52}" + "".join(f"{condition:>15}" for condition in CONDITIONS)]
    for measure, (out_of, _) in MEASURES.items():
        total = len(part) if out_of is None else meant[out_of]
        lines.append(f"  {measure + f' (of {total})':52}"
                     + "".join(f"{counts[condition][measure]:>15}" for condition in CONDITIONS))
    return lines, counts


def read_author_labels(path, sets):
    """The author's blind labels, matched to the saved runs by set and position; the turn text must match too."""
    rows = {(row["set"], row["index"]): row for row in json.loads(path.read_text())["turns"]}
    relabelled, pairs, cant_tell = [], [], 0
    for name, _, part in sets:
        mine = []
        for index, facts in enumerate(part, start=1):
            row = rows.get((name, index))
            if not row or row["turn"] != facts["turn"]:
                sys.exit(f"{path.name}: no label for {name} turn {index}, or its text differs from the saved run")
            if row["label"] not in MEANT:
                cant_tell += 1
                continue
            pairs.append((facts["meant"], row["label"]))
            mine.append(dict(facts, meant=row["label"]))
        relabelled.append((name, mine))
    relabelled.append(("all", [facts for _, part in relabelled for facts in part]))
    return relabelled, pairs, cant_tell


def author_label_lines(path, relabelled, pairs, cant_tell):
    same = sum(first == second for first, second in pairs)
    kappa = cohen_kappa(pairs)
    lines = ["", f"With the author's blind labels as what was meant ({path.relative_to(ROOT)})",
             f"  The author labelled every turn without seeing the AI's labels, and could not tell on {cant_tell}.",
             f"  Of the {len(pairs)} turns the author labelled, {same} have the label the AI meant "
             f"({100 * same / len(pairs):.0f}%); Cohen's kappa {kappa:.2f}.",
             "  The AI's label (rows) against the author's (columns):",
             f"  {'':12}" + "".join(f"{kind:>10}" for kind in MEANT)]
    for kind in MEANT:
        lines.append(f"  {kind:12}" + "".join(f"{sum(1 for pair in pairs if pair == (kind, other)):>10}" for other in MEANT))
    saved = {"file": str(path.relative_to(ROOT)), "labelled": len(pairs), "cant_tell": cant_tell, "same": same,
             "kappa": kappa, "confusion": {kind: {other: sum(1 for pair in pairs if pair == (kind, other))
                                                  for other in MEANT} for kind in MEANT}, "sets": {}}
    for name, part in relabelled:
        meant = meant_counts(part)
        table, counts = table_lines(part)
        lines += ["", f"  {name}, by the author's labels: {len(part)} turns ({meant['question']} questions, "
                      f"{meant['answer']} answers, {meant['thinking']} thinking aloud, {meant['unsure']} answer-plus-check)"]
        lines += table
        pair = paired(part, "questions recorded as answers")
        lines.append(f"  Questions recorded as answers, turn by turn: by the model alone only {pair['model alone only']}, "
                     f"by TurnCheck only {pair['TurnCheck only']}; exact McNemar p = {pair['p']:.3f}")
        saved["sets"][name] = {"turns": len(part), "meant": meant, "counts": counts,
                               "paired": {measure: paired(part, measure) for measure in PAIRED}}
    return lines, saved


def compare_runs(paths, labels_path=None):
    sets = []
    for path in (path.resolve() for path in paths):
        facts = [turn_facts(saved) for saved in json.loads(path.read_text())]
        sets.append((path.stem.split("-", 3)[-1], path, facts))
    by_author = read_author_labels(labels_path.resolve(), sets) if labels_path else None
    sets.append(("all", None, [facts for _, _, part in sets for facts in part]))

    lines = [f"Three ways to handle the same turns · {time.strftime('%Y-%m-%d %H:%M')}",
             "Worked out from what these runs logged; the model was not called again:"]
    lines += [f"  {path.relative_to(ROOT)}" for _, path, _ in sets if path]
    lines += ["Every turn was written by the AI assistant and typed, so this shows how each way handles these turns,",
              "not how real candidates would fare.", "",
              "  fixed script   every turn is recorded as an answer",
              "  model alone    the model's label decides: answer is recorded, question gets a sheet reply,",
              "                 unfinished waits; it never asks",
              "  TurnCheck      the frozen rule (tag frozen-v1): what the run actually did"]
    saved_counts = {}
    for name, path, part in sets:
        meant = meant_counts(part)
        no_label = sum(1 for facts in part if facts["label"] is None)
        label_ms = [facts["label_ms"] for facts in part]
        entry_ms = [facts["entry_ms"] for facts in part if facts["entry_ms"] is not None]
        lines += ["", f"{name}: {len(part)} turns ({meant['question']} questions, {meant['answer']} answers, "
                      f"{meant['thinking']} thinking aloud, {meant['unsure']} answer-plus-check)"]
        table, counts = table_lines(part)
        lines += table
        asked = [facts for facts in part if treated_by("TurnCheck", facts) == "unsure"]
        saved_error = sum(1 for facts in asked if verdict(facts["meant"], treated_by("model alone", facts)) != "ok")
        lines.append(f"  Of TurnCheck's {len(asked)} asks, {saved_error} were on turns the model alone would have got wrong; "
                     f"{len(asked) - saved_error} were on turns it would have got right.")
        if no_label:
            lines.append(f"  The model gave no label on {no_label} turns; 'model alone' counts them as not handled.")
        lines.append(f"  Time per reading in the run: label call median {statistics.median(label_ms) / 1000:.2f}s"
                     + (f"; the {len(entry_ms)} {'turn' if len(entry_ms) == 1 else 'turns'} TurnCheck read as a question also needed "
                        f"a sheet-entry call, median "
                        f"{statistics.median(entry_ms) / 1000:.2f}s" if entry_ms else "") + ".")
        summary = path and path.with_suffix(".txt")
        if summary and summary.exists():
            stated = re.search(r"Handled as meant: (\d+) of", summary.read_text())
            same = stated and int(stated.group(1)) == counts["TurnCheck"]["handled as meant"]
            lines.append(f"  Check: TurnCheck's 'handled as meant' {'matches' if same else 'DIFFERS FROM'} "
                         f"{summary.relative_to(ROOT)}.")
        pairs = {measure: paired(part, measure) for measure in PAIRED}
        lines.append("  Turn by turn, model alone against TurnCheck (exact McNemar test, two-sided):")
        for measure, pair in pairs.items():
            lines.append(f"    {measure}: by the model alone only {pair['model alone only']}, "
                         f"by TurnCheck only {pair['TurnCheck only']}; p = {pair['p']:.3f}")
        sure = label_confidence(part)
        if sure["right"]["n"] and sure["wrong"]["n"]:
            lines.append(f"  The model's probability for its own label (answer-plus-check turns left out): median "
                         f"{sure['right']['median']:.2f} on the {sure['right']['n']} labels it got right, "
                         f"{sure['wrong']['median']:.2f} on the {sure['wrong']['n']} it got wrong "
                         f"(0.95 or higher on {sure['wrong']['at_least_0_95']} of those).")
        sources = ask_sources(part)
        lines.append(f"  TurnCheck's two readings disagreed on {sources['readings_disagreed']} of its "
                     f"{sources['asks']} asks.")
        saved_counts[name] = {"turns": len(part), "meant": meant, "counts": counts,
                              "asks": len(asked), "asks_on_turns_the_model_alone_got_wrong": saved_error,
                              "asks_where_the_readings_disagreed": sources["readings_disagreed"],
                              "paired": pairs, "label_confidence": sure,
                              "label_ms_median": statistics.median(label_ms),
                              "entry_ms_median": statistics.median(entry_ms) if entry_ms else None}

    author = None
    if by_author:
        author_lines, author = author_label_lines(labels_path.resolve(), *by_author)
        lines += author_lines
    out = fresh_path(ROOT / "results", f"{time.strftime('%Y-%m-%d')}-three-conditions", ".txt")
    out.write_text("\n".join(lines) + "\n")
    out.with_suffix(".json").write_text(json.dumps(
        {"made": time.strftime("%Y-%m-%d"), "runs": [str(path.relative_to(ROOT)) for _, path, _ in sets if path],
         "conditions": CONDITIONS, "measures": {name: out_of or "all" for name, (out_of, _) in MEASURES.items()},
         "sets": saved_counts, "author_labels": author}, indent=1))
    print("\n".join(lines))
    print(f"\nSaved to {out.relative_to(ROOT)} (and .json)")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("turns", "interview", "compare"))
    parser.add_argument("files", type=Path, nargs="+")
    parser.add_argument("--model", default="qwen2.5:7b")
    parser.add_argument("--script", type=Path, default=ROOT / "interview" / "data-engineer.json")
    parser.add_argument("--labels", type=Path, help="compare only: the author's blind labels, results/*-blind-labels.json")
    args = parser.parse_args()
    if args.mode == "compare":
        return compare_runs(args.files, args.labels)  # saved runs only: no model needed
    if len(args.files) != 1:
        parser.error(f"{args.mode} takes one file")

    reader = OllamaReader(args.model)
    if not reader.warm_up():
        sys.exit("Ollama is not answering. Start it, and check the model with: ollama list")
    script = json.loads(args.script.read_text())
    (replay_turns if args.mode == "turns" else replay_interview)(args.files[0], script, args.script.name, reader)


if __name__ == "__main__":
    main()
