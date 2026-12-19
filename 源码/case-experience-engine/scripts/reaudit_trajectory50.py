"""Offline, fail-closed re-audit of the frozen 50-patient experiment.

Original forecasts, gold and reviews are read-only. This uses saved anonymous
review decisions, not model calls, and withholds arm summaries while any source,
gold or semantic judgement is unresolved. Legacy sandbox paths are relocated
only for reading; file contents and hashes remain unchanged.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPERIMENT = ROOT / "data/experiments/trajectory50_20261012_v1"
SCORING = ROOT / "data/experiments/trajectory50_scoring_20261012_v1"
DEFAULT_OUT = ROOT / "data/experiments/trajectory50_reaudit_20261013_v1"
CLASSIFICATIONS = {"MATCH", "NON_INCREMENTAL", "VAGUE", "CONTRADICTED",
                   "OVERCLAIM", "UNOBSERVED", "GOLD_GAP"}


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def relocate(path):
    marker = "case-experience-engine/"
    return ROOT / path.split(marker, 1)[1] if marker in path else Path(path)


def check_judgement(row, case):
    indices = {p["prediction_index"] for p in case["predictions"]}
    assert row["prediction_index"] in indices, "UNKNOWN_PREDICTION_INDEX"
    classification = row["classification"]
    assert classification in CLASSIFICATIONS, "UNKNOWN_CLASSIFICATION"
    assert row.get("reason", "").strip(), "UNEXPLAINED_JUDGEMENT"
    assert bool(row["gold_event_ids"]) == (classification == "MATCH"), "MATCH_IDS_INCONSISTENT"
    assert set(row["gold_event_ids"]) <= {g["id"] for g in case["gold"]}, "UNKNOWN_GOLD_ID"
    if classification not in {"VAGUE", "UNOBSERVED"}:
        assert row["evidence"], "EVIDENCE_REQUIRED"
    source = case["source"]
    baseline = {d["document_id"]: d["text"] for d in source["baseline_documents"]}
    hidden = {d["document_id"]: d["text"] for d in source["documents"]}
    allowed = baseline if classification == "NON_INCREMENTAL" else (
        hidden if classification in {"MATCH", "CONTRADICTED", "OVERCLAIM", "GOLD_GAP"}
        else baseline | hidden)
    for ref in row["evidence"]:
        assert ref["document_id"] in allowed, "EVIDENCE_FROM_WRONG_PHASE"
        assert ref["quote"] and ref["quote"] in allowed[ref["document_id"]], "QUOTE_NOT_LITERAL"


def independent_score(gold, rows):
    """Enumerate assignments (at most five predictions); no scorer helper reuse."""
    best = {}

    def search(position, used, assignments):
        nonlocal best
        if position == len(rows):
            if len(assignments) > len(best):
                best = dict(assignments)
            return
        row = rows[position]
        search(position + 1, used, assignments)
        if row["classification"] == "MATCH":
            for gid in row["gold_event_ids"]:
                if gid not in used:
                    assignments[row["prediction_index"]] = gid
                    search(position + 1, used | {gid}, assignments)
                    del assignments[row["prediction_index"]]

    search(0, set(), {})
    unknown = sum(r["classification"] == "UNOBSERVED" for r in rows)
    n = len(rows) - unknown
    tp = len(best)
    return {"tp": tp, "fp": n - tp, "fn": len(gold) - tp,
            "unobserved": unknown, "f1": 2 * tp / (n + len(gold)) if n + len(gold) else 0,
            "matched": best,
            "diagnosis_hits": sum(g["category"] == "diagnosis" for g in gold if g["id"] in best.values())}


def run(out):
    original_snapshot = read(out / "original_snapshot.json")
    for filename, expected in original_snapshot["sha256"].items():
        assert sha(ROOT / filename) == expected, f"ORIGINAL_CHANGED: {filename}"
    manifest = read(EXPERIMENT / "manifest.json")
    integrity = {"original_files_unchanged": len(original_snapshot["sha256"])}
    for name in ("artifact_hashes", "code_hashes"):
        for filename, expected in manifest[name].items():
            assert sha(relocate(filename)) == expected, f"FROZEN_CHANGED: {filename}"
        integrity[name] = len(manifest[name])
    assert sha(EXPERIMENT / "evaluator_only/gold.json") == manifest["gold_sha256"]
    identities = read(SCORING / "evaluator_only/blind_map.json")
    gold_review = read(out / "gold_source_review.json")
    # Every material source/label issue holds all four arms of the same patient.
    # No exclusion or zero score is used as a substitute for an unresolved grade.
    held_patients = {x["study_id"] for x in gold_review["issues"] if x["status"] == "NEEDS_REVIEW"}
    changes = {}; unresolved = []; coverage = []; considered = set()
    for part in sorted(out.glob("decisions_chunk*.json")):
        value = read(part)
        coverage.append({"file": part.name, "sha256": sha(part), "coverage": value.get("coverage")})
        considered.update(value.get("reviewed_blind_ids", value.get("qids", [])))
        part_coverage = value.get("coverage", [])
        entries = part_coverage.get("per_case", []) if isinstance(part_coverage, dict) else part_coverage
        considered.update(entry["blind_id"] for entry in entries)
        for change in value.get("changes", []):
            key = (change["blind_id"], change["prediction_index"])
            assert key not in changes, f"DUPLICATE_DECISION: {key}"
            changes[key] = change
        unresolved.extend(value.get("unresolved", []))
    overrides_path = out / "lead_decisions.json"
    if overrides_path.exists():
        lead = read(overrides_path)
        for decision in lead.get("rejected_changes", []):
            changes.pop((decision["blind_id"], decision["prediction_index"]), None)
        for change in lead.get("changes", []):
            changes[(change["blind_id"], change["prediction_index"])] = change
        dismissed = {(d["blind_id"], d["prediction_index"], d["issue"]) for d in lead.get("resolved_issues", [])}
        unresolved = [u for u in unresolved if (u["blind_id"], u["prediction_index"], u["issue"]) not in dismissed]
        unresolved.extend(lead.get("unresolved", []))
    # Identical events must receive the same semantic judgement against the
    # same frozen source/gold. Deduplication happens only during assignment.
    event_groups = {}
    for qid, identity in sorted(identities.items()):
        case = read(out / "anonymous_cases" / f"{qid}.json")
        if case["generation_status"] != "READY":
            continue
        events = {p["prediction_index"]: p["event"] for p in case["predictions"]}
        for original in case["prior_judgements"]:
            idx = original["prediction_index"]
            row = changes.get((qid, idx), original)
            key = (identity["study_id"], events[idx])
            event_groups.setdefault(key, []).append({
                "blind_id": qid, "prediction_index": idx,
                "classification": row["classification"],
                "gold_event_ids": sorted(row["gold_event_ids"]),
            })
    consistency_conflicts = []
    for (sid, event), members in event_groups.items():
        signatures = {(m["classification"], tuple(m["gold_event_ids"])) for m in members}
        if len(signatures) > 1:
            consistency_conflicts.append({"study_id": sid, "event": event, "members": members})
            for member in members:
                unresolved.append({
                    "blind_id": member["blind_id"], "prediction_index": member["prediction_index"],
                    "issue": "IDENTICAL_EVENT_INCONSISTENT_JUDGEMENT", "evidence": [],
                    "reason": "同一患者、同一句预测对照相同冻结病历与标签，裁决不一致；暂停计分，等待统一语义裁决。",
                })
    pending_qids = {u["blind_id"] for u in unresolved}
    gold_gap_patients = {
        identities[u["blind_id"]]["study_id"] for u in unresolved
        if "GOLD_GAP" in u["issue"] or u["issue"] in {
            "GOLD_BASELINE_NON_INCREMENTAL", "GOLD_EVIDENCE_MISMATCH", "GOLD_EXECUTION_UNCERTAIN"}
    }
    classifications_before = Counter(); classifications_after = Counter(); transitions = Counter()
    rows = []; pending = []; known_qids = set(identities)
    assert {key[0] for key in changes} <= known_qids, "UNKNOWN_BLIND_ID"
    assert pending_qids <= known_qids, "UNKNOWN_PENDING_ID"
    sm = read(SCORING / "manifest.json")
    for qid, identity in sorted(identities.items()):
        case = read(out / "anonymous_cases" / f"{qid}.json")
        source_path = EXPERIMENT / "evaluator_only/source" / f"{identity['study_id']}.json"
        prediction_path = EXPERIMENT / "predictions" / f"{identity['study_id']}_{identity['arm']}.json"
        bound_case = {"predictions": case["predictions"] if case["generation_status"] == "READY" else [],
                      "gold": case["gold"], "source": case["source"], "generation_status": case["generation_status"],
                      "prediction_file_sha256": sha(prediction_path), "source_file_sha256": sha(source_path)}
        result_path = SCORING / "results" / f"{qid}.json"
        original_result = read(result_path)
        assert digest(bound_case) == sm["input_hashes"][qid] == original_result["input_hash"], f"CASE_BINDING: {qid}"
        original_review = SCORING / "evaluator_only/reviews" / f"{qid}.json"
        if original_review.exists():
            assert read(original_review)["result_sha256"] == sha(result_path), f"STALE_REVIEW: {qid}"
        reasons = []
        if identity["study_id"] in held_patients:
            reasons.append("SOURCE_OR_FROZEN_LABEL_NEEDS_REVIEW")
        if identity["study_id"] in gold_gap_patients:
            reasons.append("PATIENT_GOLD_COMPLETENESS_NEEDS_REVIEW_ALL_ARMS_HELD")
        if qid in pending_qids:
            reasons.append("SEMANTIC_JUDGEMENT_OR_GOLD_GAP_NEEDS_REVIEW")
        if original_result["status"] == "GENERATION_FAILED":
            grade = {"tp": 0, "fp": 0, "fn": len(case["gold"]), "unobserved": 0,
                     "f1": 0, "matched": {}, "diagnosis_hits": 0}
            approved_rows = []
        else:
            if qid not in considered:
                reasons.append("SEMANTIC_REVIEW_COVERAGE_NOT_RECORDED")
            approved_rows = []
            for original in case["prior_judgements"]:
                key = (qid, original["prediction_index"])
                classifications_before[original["classification"]] += 1
                if key in changes:
                    change = changes[key]
                    assert change["prior_classification"] == original["classification"], f"STALE_CLASSIFICATION: {key}"
                    row = {k: change[k] for k in ("prediction_index", "classification", "gold_event_ids", "evidence", "reason")}
                    transitions[f"{original['classification']}->{row['classification']}"] += 1
                else:
                    row = dict(original)
                check_judgement(row, case)
                classifications_after[row["classification"]] += 1
                if row["classification"] == "GOLD_GAP":
                    reasons.append("GOLD_GAP")
                approved_rows.append(row)
            assert {x["prediction_index"] for x in approved_rows} == {p["prediction_index"] for p in case["predictions"]}, f"INCOMPLETE_REVIEW: {qid}"
            assert len(approved_rows) == len(case["predictions"]), f"DUPLICATE_REVIEW: {qid}"
            grade = independent_score(case["gold"], approved_rows) if not reasons else None
        if reasons:
            grade = None
            pending.append({"blind_id": qid, **identity, "reasons": sorted(set(reasons))})
        payload = {"blind_id": qid, "status": "NEEDS_REVIEW" if reasons else "READY",
                   "original_result_sha256": sha(result_path),
                   "original_review_sha256": sha(original_review) if original_review.exists() else None,
                   "anonymous_case_sha256": sha(out / "anonymous_cases" / f"{qid}.json"),
                   "judgements": approved_rows, "pending_reasons": reasons,
                   "generation_status": case["generation_status"], "score": grade}
        write(out / "reviews" / f"{qid}.json", payload)
        rows.append({"blind_id": qid, **identity, "status": payload["status"], "score": grade})
    for issue in unresolved:
        case = read(out / "anonymous_cases" / f"{issue['blind_id']}.json")
        docs = {d["document_id"]: d["text"] for d in case["source"]["baseline_documents"] + case["source"]["documents"]}
        for ref in issue.get("evidence", []):
            assert ref["document_id"] in docs and ref["quote"] in docs[ref["document_id"]], "UNBOUND_PENDING_EVIDENCE"
    arms = None
    if not pending:
        arms = {}
        for arm in "ABCD":
            group = [r["score"] for r in rows if r["arm"] == arm]
            assert len(group) == 50
            arms[arm] = {"f1": sum(r["f1"] for r in group) / 50,
                         **{k: sum(r[k] for r in group) for k in ("tp", "fp", "fn", "unobserved", "diagnosis_hits")}}
    value = {"status": "NEEDS_REVIEW" if pending else "READY", "patients": 50, "answers": len(rows),
             "scored_answers": sum(r["score"] is not None for r in rows), "pending_answers": len(pending),
             "changed_nodes": len(changes), "transition_counts": dict(transitions),
             "classifications_before": dict(classifications_before), "classifications_after": dict(classifications_after),
             "arm_summary": arms, "pending": pending, "unresolved_nodes": unresolved,
             "gold_source_issues": gold_review["issues"], "rows": rows, "coverage": coverage,
             "identical_event_conflicts": consistency_conflicts,
             "integrity": integrity, "metric": "patient_equal_weight_key_event_F1",
             "reviewer": "Codex_semantic_reaudit_not_doctor", "created_at": datetime.now().astimezone().isoformat(),
             "limitations": ["No gold or input edits after predictions; any unresolved node blocks formal four-arm summary.",
                             "Full prediction semantic screening and literal citation checks; targeted source searches, not exhaustive clinical verification."]}
    write(out / "evaluation_reaudited.json", value)
    print(json.dumps({k: value[k] for k in ("status", "answers", "scored_answers", "pending_answers", "changed_nodes", "transition_counts", "integrity")}, ensure_ascii=False))
    return value


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUT)
    run(parser.parse_args().output_dir.resolve())
