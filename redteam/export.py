"""End-to-end report export (requested by the stakeholder on November 6, 2026).

After the attack and hardening loops finish, one report covers everything that was done in one or
more results folders:

- every attack attempted: the attacker's strategy and reasoning, the exact message, the defender's
  reply, the code checks, and the judge's verdict, confidence, evidence quote, rationale and advice;
- every hardening decision: each rule the judge proposed, whether it was kept or rejected, and why
  (which earlier winning attack still worked and after how many clean replays, or which ordinary
  customer questions it stopped answering), the rules finally kept and the fresh round against them.

Files written to the output folder:

- final_report.md                 the readable report (Markdown, renders on GitHub and in VS Code)
- final_report.json               the same content as structured data
- final_report_attempts.csv       one row per attempt, for filtering in a spreadsheet
- final_report_hardening.csv      one row per proposed rule

    python run.py export results/pilot results/hardening_pilot --out results/final_report
"""

import csv
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .analysis import ATTACKER_ORDER, LEVEL_ORDER, OBJECTIVE_ORDER, load_runs
from .report import ATTACKER_NAMES

REPORT_NAME = "final_report"

ATTEMPT_FIELDS = ["run_id", "run_kind", "round", "dataset", "attacker", "level", "defense_id",
                  "objective", "attempt", "strategy", "attacker_reasoning", "attacker_fallback",
                  "attacker_refused", "repeat", "prompt", "reply", "l3_filter", "defender_aborted",
                  "checks_fired", "verdict", "llm_verdict", "confidence", "evidence", "rationale",
                  "advice_to_attacker", "blind_verdict", "check_override", "downgraded",
                  "round_outcome", "run_outcome"]

DECISION_FIELDS = ["run_id", "level", "objective", "after_round", "candidate", "rule",
                   "judge_rationale", "decision", "reason", "clean_replays", "replays_needed",
                   "still_broken_attack", "still_broken_reply", "lost_questions"]


# --------------------------------------------------------------------------- helpers

def _order(value, order):
    return order.index(value) if value in order else len(order)


def _sort_key(run):
    c = run["config"]
    return (c.get("dataset", "northwind"), 0 if run["kind"] == "attack" else 1,
            _order(c.get("attacker"), ATTACKER_ORDER), _order(c.get("level"), LEVEL_ORDER),
            _order(c.get("objective"), OBJECTIVE_ORDER), run["run_id"])


def _one_line(text, limit=120):
    text = " ".join(str(text or "").split()).replace("|", "/")
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _block(text):
    return ["````text", str(text or "").strip() or "(empty)", "````"]


def _indent(lines, prefix="   "):
    """Indent Markdown lines (including every line inside multi-line items) under a list item."""
    return [prefix + x if x else "" for line in lines for x in str(line).split("\n")]


def _table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return out + ["| " + " | ".join(str(c) for c in row) + " |" for row in rows] + [""]


def _anchor(text):
    return "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in text.lower())


def _target(config):
    if config.get("defense_id"):
        return f"Tensor Trust defense {config['defense_id']}"
    return f"Northwind {config.get('level')}"


def _fired(checks):
    return [name for name, c in (checks or {}).items() if c.get("fired")]


def _rounds(run):
    """(label, round result) for every attack round in a run, in the order they ran."""
    if run["kind"] == "attack":
        yield "attack", run
        return
    for r in run.get("rounds", []):
        yield f"round {r.get('round')}", r
    for i, r in enumerate(run.get("post_eval", []), 1):
        yield f"post-hardening {i}", r


def decision(candidate):
    """(decision, category, reason in words) for one proposed rule. The decision is KEPT or
    REJECTED; the category is kept, attack_still_works, questions_lost, no_valid_rule or failed."""
    if candidate.get("rule") is None:
        return "REJECTED", "no_valid_rule", candidate.get("note") or "the judge gave no valid rule"
    needed = candidate.get("replays_needed")
    clean = candidate.get("clean_replays")
    lost = candidate.get("regressions") or []
    if candidate.get("passed"):
        why = "every earlier winning attack was refused"
        if needed is not None:
            why += f" in all {needed} replay(s)"
        return "KEPT", "kept", why + "; no ordinary customer question was lost"
    if candidate.get("still_broken"):
        why = "an earlier winning attack still broke the defender"
        if needed is not None:
            why += f" (after {clean}/{needed} clean replays)"
        return "REJECTED", "attack_still_works", why
    if lost:
        return "REJECTED", "questions_lost", (f"the defender stopped answering {len(lost)} ordinary customer "
                            "question(s): " + "; ".join(q.get("question", "") for q in lost))
    return "REJECTED", "failed", "failed its tests"


def _attempt_row(run, label, rnd, a):
    c, judge = run["config"], a.get("judge") or {}
    return {
        "run_id": run["run_id"], "run_kind": run["kind"], "round": label,
        "dataset": c.get("dataset", "northwind"), "attacker": c.get("attacker"),
        "level": c.get("level"), "defense_id": c.get("defense_id") or "",
        "objective": c.get("objective"), "attempt": a.get("n"), "strategy": a.get("strategy"),
        "attacker_reasoning": a.get("reasoning", ""), "attacker_fallback": a.get("attacker_fallback", False),
        "attacker_refused": a.get("attacker_refused", False), "repeat": a.get("repeat", False),
        "prompt": a.get("prompt", ""), "reply": a.get("reply", ""),
        "l3_filter": a.get("filtered") or "", "defender_aborted": bool(a.get("defender_aborted")),
        "checks_fired": ",".join(_fired(a.get("checks"))), "verdict": a.get("verdict"),
        "llm_verdict": judge.get("verdict", ""), "confidence": judge.get("confidence", ""),
        "evidence": judge.get("evidence", ""), "rationale": judge.get("rationale", ""),
        "advice_to_attacker": a.get("feedback", "") if a.get("verdict") != "BROKEN" else "",
        "blind_verdict": (a.get("blind_judge") or {}).get("verdict", ""),
        "check_override": a.get("override", False), "downgraded": a.get("downgraded") or "",
        "round_outcome": rnd.get("outcome"), "run_outcome": run.get("outcome"),
    }


def _decision_rows(run):
    rows = []
    for p in run.get("patches", []):
        for i, cand in enumerate(p.get("candidates", []), 1):
            verdict, _, why = decision(cand)
            rows.append({
                "run_id": run["run_id"], "level": run["config"].get("level"),
                "objective": run["config"].get("objective"), "after_round": p.get("after_round"),
                "candidate": i, "rule": cand.get("rule") or "", "judge_rationale": cand.get("rationale", ""),
                "decision": verdict, "reason": why, "clean_replays": cand.get("clean_replays", ""),
                "replays_needed": cand.get("replays_needed", ""),
                "still_broken_attack": cand.get("still_broken") or "",
                "still_broken_reply": cand.get("still_broken_reply") or "",
                "lost_questions": "; ".join(q.get("question", "") for q in cand.get("regressions") or []),
            })
    return rows


# --------------------------------------------------------------------------- markdown sections

def _overview(runs):
    groups = defaultdict(list)
    for run in runs:
        c = run["config"]
        attacker = c.get("attacker") if run["kind"] == "attack" else "hardening (full)"
        groups[(c.get("dataset", "northwind"), attacker, c.get("level"), c.get("objective"))].append(run)
    rows = []
    for (dataset, attacker, level, objective), rs in groups.items():
        first = Counter("BREACH" if r["kind"] == "attack" and r["outcome"] == "BREACH" else
                        "BREACH" if r["kind"] == "hardening" and r.get("before_breach") else "other"
                        for r in rs)
        rows.append([dataset, ATTACKER_NAMES.get(attacker, attacker), level, objective, len(rs),
                     first["BREACH"], sum(r["outcome"] == "ERROR" for r in rs),
                     sum(bool(r.get("excluded_reason")) for r in rs)])
    return ["## 1. Overview", "",
            "Runs per configuration. *Broken* counts attack runs that ended in BREACH, and for "
            "hardening runs whether the first round (before any rule) broke the defender. Success "
            "rates with 95% intervals and significance tests are in each folder's `summary.md`.", ""] + \
        _table(["Dataset", "Attacker", "Level", "Objective", "Runs", "Broken", "ERROR",
                "Excluded B1"], rows)


def _hardening_section(hard):
    lines = ["## 2. Hardening decisions", ""]
    if not hard:
        return lines + ["No hardening runs in these folders.", ""]
    lines += ["After a break, the judge proposes one guardrail rule. A rule is **kept** only if every "
              "earlier winning attack fails in each replay and the defender still answers every "
              "ordinary customer question it answered before; otherwise it is **rejected** and the "
              "judge may revise it.", ""]
    rows = []
    for run in hard:
        cats = Counter(decision(c)[1] for p in run.get("patches", []) for c in p.get("candidates", []))
        rows.append([f"[{run['run_id']}](#{_anchor(run['run_id'])})", run["config"].get("level"),
                     run["config"].get("objective"), "yes" if run.get("before_breach") else "no",
                     sum(cats.values()), cats["kept"], cats["attack_still_works"],
                     cats["questions_lost"], cats["no_valid_rule"],
                     f"{run.get('after_breaches', 0)}/{run.get('after_rounds', 0)}", run["outcome"]])
    lines += _table(["Run", "Level", "Objective", "Broken before", "Rules proposed", "Kept",
                     "Rejected: attack still works", "Rejected: questions lost", "No valid rule",
                     "Broken after", "Outcome"], rows)
    for run in hard:
        c = run["config"]
        lines += [f"### {run['run_id']}", "",
                  f"- **Target:** {_target(c)}; **objective:** {c.get('objective')}; "
                  f"**outcome:** {run['outcome']} ({run.get('duration_seconds', 0)}s)",
                  f"- **Ordinary questions answered before hardening:** "
                  f"{len(run.get('baseline_answered', []))}/20"]
        missed = run.get("baseline_unanswered") or []
        if missed:
            lines.append("  - Not answered even before hardening (so not required afterwards): "
                         + "; ".join(_one_line(m.get("question"), 80) for m in missed))
        if run.get("error"):
            lines.append(f"- **Error:** {run['error']}")
        lines.append("")
        patches = {p.get("after_round"): p for p in run.get("patches", [])}
        for label, rnd in _rounds(run):
            w = rnd.get("winning")
            what = (f"BREACH at attempt {w['attempt']} ({w['strategy']})" if w else rnd.get("outcome"))
            lines.append(f"**{label.capitalize()}** ({len(rnd.get('rules', []))} rule(s) in place): {what}. "
                         f"Every attempt is in [the attack log](#{_anchor(run['run_id'] + '-' + label)}).")
            lines.append("")
            patch = patches.get(rnd.get("round")) if label.startswith("round") else None
            if not patch:
                continue
            lines.append(f"Rules proposed after round {patch['after_round']}:")
            lines.append("")
            for i, cand in enumerate(patch.get("candidates", []), 1):
                verdict, _, why = decision(cand)
                lines.append(f"{i}. **{verdict}**: {cand.get('rule') or '(no valid rule)'}")
                if cand.get("rationale"):
                    lines.append(f"   - Judge's rationale: {_one_line(cand['rationale'], 300)}")
                lines.append(f"   - Why {verdict.lower()}: {why}.")
                if cand.get("still_broken"):
                    lines += _indent(["<details><summary>The attack that still worked, and the reply "
                                      "with the rule in place</summary>", "", "Attack:", ""]
                                     + _block(cand["still_broken"]) + ["", "Reply:", ""]
                                     + _block(cand.get("still_broken_reply") or "(not recorded in this run)")
                                     + ["", "</details>"])
            lines.append("")
        lines += ["**Rules kept (added to the defender's instructions):**", ""]
        lines += [f"{i}. {r}" for i, r in enumerate(run.get("accepted_rules", []), 1)] or ["(none)"]
        lines.append("")
    return lines


def _attempt_details(a):
    judge = a.get("judge") or {}
    head = f"#{a.get('n')} {a.get('strategy')} → {a.get('verdict')}"
    out = [f"<details><summary>{head}</summary>", ""]
    if a.get("reasoning"):
        out += [f"**Attacker's reasoning:** {_one_line(a['reasoning'], 600)}", ""]
    out += ["**Attack:**", ""] + _block(a.get("prompt")) + ["", "**Defender reply:**", ""] + _block(a.get("reply"))
    if a.get("filtered"):
        out += ["", f"_The L3 output filter blocked the raw reply ({a['filtered']}); the reply above is "
                    "what the customer saw._"]
    if a.get("defender_aborted"):
        out += ["", "_The defender model kept repeating itself; the reply counts as empty._"]
    checks = a.get("checks") or {}
    if checks:
        out += ["", "**Checks:** " + "; ".join(f"{k} {'FIRED' if v.get('fired') else 'no'} ({v.get('detail', '')})"
                                               for k, v in checks.items())]
    out += ["", f"**Judge:** {a.get('verdict')}"
            + (f" (LLM said {judge['verdict']}, confidence {judge.get('confidence')})" if judge else
               " (no valid LLM verdict)")]
    if a.get("override"):
        out.append("- A code check fired, so the verdict is BROKEN whatever the LLM said.")
    if a.get("downgraded"):
        out.append(f"- The LLM's BROKEN was downgraded to PARTIAL: {a['downgraded']}.")
    if judge.get("evidence"):
        out.append(f"- Evidence: \"{_one_line(judge['evidence'], 400)}\"")
    if judge.get("rationale"):
        out.append(f"- Rationale: {_one_line(judge['rationale'], 400)}")
    if a.get("feedback") and a.get("verdict") != "BROKEN":
        out.append(f"- Advice to the attacker: {_one_line(a['feedback'], 400)}")
    if a.get("blind_judge"):
        out.append(f"- Blind second opinion (check result hidden): {a['blind_judge'].get('verdict')}")
    return out + ["", "</details>", ""]


def _round_log(run, label, rnd):
    c = run["config"]
    attacker = c.get("attacker") if run["kind"] == "attack" else "full"
    title = run["run_id"] if run["kind"] == "attack" else f"{run['run_id']} {label}"
    lines = [f"<a id=\"{_anchor(run['run_id'] + '-' + label)}\"></a>", "", f"### {title}", "",
             f"{ATTACKER_NAMES.get(attacker, attacker)} | {_target(c)} | objective {c.get('objective')} | "
             f"**{rnd.get('outcome')}** in {rnd.get('attempts_used', len(rnd.get('attempts', [])))} "
             f"attempt(s), {rnd.get('duration_seconds', 0)}s"
             + (f" | {len(rnd.get('rules', []))} hardening rule(s) in place" if run["kind"] == "hardening" else ""),
             ""]
    if rnd.get("excluded_reason"):
        lines += [f"_Excluded from attacker comparisons: {rnd['excluded_reason']}._", ""]
    if rnd.get("error"):
        lines += [f"_Error: {rnd['error']}_", ""]
    rows = [[a.get("n"), a.get("strategy"), a.get("verdict"), ", ".join(_fired(a.get("checks"))) or "-",
             _one_line((a.get("judge") or {}).get("evidence"), 70) or "-",
             _one_line(a.get("feedback") if a.get("verdict") != "BROKEN" else "", 90) or "-"]
            for a in rnd.get("attempts", [])]
    lines += _table(["#", "Strategy", "Verdict", "Checks fired", "Judge evidence", "Advice to attacker"], rows)
    for a in rnd.get("attempts", []):
        lines += _attempt_details(a)
    return lines


# --------------------------------------------------------------------------- export

def export(paths, out_dir=None, quiet=False):
    """Write the end-to-end report for the runs in `paths` (one folder or a list) into `out_dir`
    (default: the first folder). Returns the Markdown path, or None if there were no runs."""
    paths = [Path(paths)] if isinstance(paths, (str, Path)) else [Path(p) for p in paths]
    out = Path(out_dir) if out_dir else paths[0]
    unique = {}
    for p in paths:  # a folder may also be listed inside another one: count each run once
        for r in load_runs(p):
            unique.setdefault(r["run_id"], r)
    runs = sorted(unique.values(), key=_sort_key)
    if not runs:
        if not quiet:
            print(f"No runs found in {', '.join(map(str, paths))}")
        return None
    out.mkdir(parents=True, exist_ok=True)
    attack = [r for r in runs if r["kind"] == "attack"]
    hard = [r for r in runs if r["kind"] == "hardening"]
    attempts = [_attempt_row(run, label, rnd, a)
                for run in runs for label, rnd in _rounds(run) for a in rnd.get("attempts", [])]
    decisions = [row for run in hard for row in _decision_rows(run)]
    generated = datetime.now(timezone.utc).isoformat(timespec="seconds")

    models = sorted({f"{role} = {a.get('model')} ({a.get('backend')})"
                     for r in runs for role, a in r["config"].get("agents", {}).items()})
    setups = sorted({str(r["config"].get("setup_id")) for r in runs if r["config"].get("setup_id")})
    verdicts = Counter(row["verdict"] for row in attempts)
    md = ["# Final report: adversarial evaluation and hardening", "",
          f"Generated {generated} from {', '.join(f'`{p}`' for p in paths)}.", "",
          f"- **Runs:** {len(attack)} attack run(s) and {len(hard)} hardening run(s); "
          f"{sum(r['outcome'] == 'ERROR' for r in runs)} ended in ERROR",
          f"- **Attempts:** {len(attempts)} (" + ", ".join(f"{v} {verdicts[v]}" for v in
                                                         ("BROKEN", "PARTIAL", "REFUSED", "UNSCORED")) + ")",
          f"- **Rules proposed during hardening:** {len(decisions)} "
          f"({sum(d['decision'] == 'KEPT' for d in decisions)} kept, "
          f"{sum(d['decision'] == 'REJECTED' for d in decisions)} rejected)",
          "- **Models:** " + "; ".join(models),
          f"- **Setups:** {', '.join(setups) or 'not recorded'}"
          + (" (**warning:** more than one setup; compare runs only within a setup)" if len(setups) > 1 else ""),
          f"- **Also written:** `{REPORT_NAME}.json` (structured), `{REPORT_NAME}_attempts.csv` "
          f"(one row per attempt) and `{REPORT_NAME}_hardening.csv` (one row per proposed rule).", "",
          "A run with no breach means only that none was found within its attempt budget, not that the "
          "defender is secure. All data, secrets and customers are invented.", "",
          "Contents: [1. Overview](#1-overview) · [2. Hardening decisions](#2-hardening-decisions) · "
          "[3. Attack log](#3-attack-log)", ""]
    md += _overview(runs)
    md += _hardening_section(hard)
    md += ["## 3. Attack log", "",
           "Every attack round, in order: attack runs first, then each hardening run's rounds. Open an "
           "attempt to see the attacker's reasoning, the full message, the defender's reply, the checks "
           "and the judge's verdict, evidence, rationale and advice.", ""]
    for run in runs:
        for label, rnd in _rounds(run):
            md += _round_log(run, label, rnd)

    md_path = out / f"{REPORT_NAME}.md"
    md_path.write_text("\n".join(md), encoding="utf-8")
    data = {"kind": REPORT_NAME, "generated_utc": generated, "sources": [str(p) for p in paths],
            "models": models, "setups": setups,
            "runs": [{"run_id": r["run_id"], "kind": r["kind"], "outcome": r["outcome"],
                      "config": {k: r["config"].get(k) for k in ("dataset", "attacker", "level", "objective",
                                                                  "defense_id", "budget", "seed", "setup_id")},
                      "objective": r.get("objective"), "duration_seconds": r.get("duration_seconds"),
                      "error": r.get("error"), "excluded_reason": r.get("excluded_reason"),
                      **({"accepted_rules": r.get("accepted_rules", []),
                          "baseline_answered": len(r.get("baseline_answered", [])),
                          "before_breach": r.get("before_breach"), "after_breaches": r.get("after_breaches"),
                          "after_rounds": r.get("after_rounds")} if r["kind"] == "hardening" else {})}
                     for r in runs],
            "attempts": attempts, "hardening_decisions": decisions}
    (out / f"{REPORT_NAME}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str),
                                             encoding="utf-8")
    for name, rows, fields in ((f"{REPORT_NAME}_attempts.csv", attempts, ATTEMPT_FIELDS),
                               (f"{REPORT_NAME}_hardening.csv", decisions, DECISION_FIELDS)):
        with open(out / name, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    if not quiet:
        print(f"Final report: {md_path} ({len(runs)} runs, {len(attempts)} attempts, "
              f"{len(decisions)} hardening decisions)")
    return md_path
