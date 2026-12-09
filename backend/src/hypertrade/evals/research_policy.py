"""Paired research-direction trials on frozen BitPro source-strategy missions.

Run in a dedicated process. The experiment owns its SQLite ARC journal. Only BitPro
supplies backtests and Paper verdicts; a research-policy version changes proposal order.
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from hypertrade.arc.avo import needs_research, run_avo_research
from hypertrade.arc.contracts import RULE_TWEAK_PROVIDER, ARCGoalV1
from hypertrade.arc.controller import ARCController
from hypertrade.arc.evolution_models import ArcForwardOutcome
from hypertrade.arc.feedback import compare_backtests
from hypertrade.arc.forward_outcomes import ForwardOutcomeLedger, outcome_id
from hypertrade.arc.rule_tweak import (
    PARAMETER_DIMENSIONS,
    parameter_dimension,
    research_direction_order,
)
from hypertrade.arc.self_test import ARCSelfTestService, _fraction, _number
from hypertrade.arc.store import configure_store, get_controller, reset_runtime, save_mission
from hypertrade.config import get_settings
from hypertrade.db import ArcMissionEvent, Database
from hypertrade.evals.memory_ablation import _digest, _lock, _runtime_digest, _write


def _rule(
    parent: str | None,
    priority: list[str],
    cases: list[dict[str, Any]],
    use_history: bool = False,
    key_votes: dict[str, int] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "parent": parent,
        "priority": priority,
        "cases": cases,
        "use_history": use_history,
    }
    body["key_votes"] = key_votes or {}
    return {**body, "id": _digest(body)}


def initial_rules() -> tuple[dict[str, Any], dict[str, Any]]:
    current = _rule(None, [], [])
    return current, _rule(current["id"], ["risk_exit", "filter_sizing", "signal_period"], [], True)


def learn_rule(current: dict[str, Any], pairs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Each discordant, sealed pair casts one vote for its successful direction."""
    votes: Counter[str] = Counter()
    key_votes: Counter[str] = Counter()
    cases = []
    for pair in pairs:
        if not pair["comparable"]:
            continue
        a, b = pair["incumbent"], pair["challenger"]
        if {a["outcome"], b["outcome"]} != {"passed", "failed"}:
            continue
        win, loss = (a, b) if a["outcome"] == "passed" else (b, a)
        winning_key = next(iter(win.get("change", {})), None)
        losing_key = next(iter(loss.get("change", {})), None)
        if winning_key and losing_key and winning_key != losing_key:
            key_votes[winning_key] += 1
            key_votes[losing_key] -= 1
        elif win["dimension"] == loss["dimension"]:
            continue
        votes[win["dimension"]] += 1
        votes[loss["dimension"]] -= 1
        cases.append(
            {
                "task": pair["task"],
                "winner": win["dimension"],
                "winning_key": winning_key,
                "losing_key": losing_key,
                "loser": loss["dimension"],
                "winning_backtest": win["backtest_id"],
                "losing_backtest": loss["backtest_id"],
            }
        )
    if not cases or not (any(votes.values()) or any(key_votes.values())):
        return None
    order = sorted(current["priority"] or PARAMETER_DIMENSIONS, key=lambda d: -votes[d])
    if not any(votes.values()):
        order = current["priority"]
    updated_keys = dict(current["key_votes"])
    updated_keys.update({k: v for k, v in key_votes.items() if v})
    if (
        order == current["priority"]
        and updated_keys == current["key_votes"]
        and not current["use_history"]
    ):
        return None
    return _rule(current["id"], order, cases, key_votes=updated_keys)


def validate_fresh(previous: list[dict[str, Any]], tasks: list[dict[str, Any]]) -> None:
    used = {row["source"] for row in previous}
    identities = {row["identity"] for row in previous}
    end = max((row["end"] for row in previous), default="")
    for row in tasks:
        if row["source"] in used or row["identity"] in identities or row["cutoff"] <= end:
            raise ValueError("task_reused_or_overlapping")
        used.add(row["source"])
        identities.add(row["identity"])


def freeze_task(db: Database, source: str, days: int) -> dict[str, Any]:
    """Use the first append-only goal event, never today's mutable mission projection."""
    if not 1 <= days <= 180:
        raise ValueError("validation_days_out_of_range")
    with db.session() as session:
        event = session.scalars(
            select(ArcMissionEvent)
            .where(
                ArcMissionEvent.mission_id == source, ArcMissionEvent.event_type == "goal_compiled"
            )
            .order_by(ArcMissionEvent.seq)
            .limit(1)
        ).first()
        if event is None:
            raise ValueError("missing_compiled_source_goal")
        goal = ARCGoalV1.model_validate(event.event_json["payload"]["goal"])
        stamp = event.created_at
    stamp = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
    ctx = goal.evolution_context or {}
    variant = ctx.get("variant_policy") or {}
    baseline = (ctx.get("baseline") or {}).get("strategy_spec") or {}
    if (
        ctx.get("target_id", "bitpro") != "bitpro"
        or not goal.research_windows
        or not baseline.get("is_source_variant")
        or not variant.get("variant_creation_supported")
        or not variant.get("parent_execution_identity_sha256")
        or goal.paper_authorization
        or goal.feedback_parent
    ):
        raise ValueError("requires_bitpro_source_variant")
    # The final window starts strictly AFTER all observations in the source event.
    cutoff = stamp.date()
    windows = goal.research_windows.model_copy(
        update={
            "validation_days": days,
            "as_of": cutoff + timedelta(days=days + goal.research_windows.embargo_days),
        }
    )
    goal.research_windows = windows
    ctx["research_windows"] = windows.model_dump(mode="json")
    goal.research_id = goal.model_name = None
    goal.provider_name = RULE_TWEAK_PROVIDER
    goal.paper_review_required = True
    goal.paper_review_mode = "human"
    goal.paper_admission = "strict"
    goal.feedback = goal.feedback.model_copy(update={"enabled": False})
    goal.budget = goal.budget.model_copy(
        update={
            **{k: 0 for k in goal.budget.model_dump() if k.endswith("_used")},
            "max_candidates": 1,
            "max_backtests": 3,
        }
    )
    # Recomputed from settled evidence visible at capture time, including late linkage.
    history = ForwardOutcomeLedger(db).evidence_for_lineage(
        target_id="bitpro", strategy_id=ctx["source_strategy_id"], as_of=stamp
    )
    identity = _digest(
        [
            variant["parent_execution_identity_sha256"],
            ctx["source_strategy_id"],
            goal.symbols,
            goal.timeframes,
            windows.model_dump(mode="json"),
        ]
    )
    return {
        "source": source,
        "identity": identity,
        "cutoff": cutoff.isoformat(),
        "end": windows.as_of.isoformat(),
        "goal": goal.model_dump(mode="json"),
        "history": history,
    }


def _priority(rule: dict[str, Any], task: dict[str, Any]) -> list[str]:
    return research_direction_order(rule["priority"], rule["use_history"], task["history"])


def _runtime() -> str:
    root = Path(__file__).resolve().parents[1]
    return _digest(
        [
            _runtime_digest(),
            *[
                _digest((root / name).read_text())
                for name in (
                    "evals/research_policy.py",
                    "arc/forward_outcomes.py",
                    "arc/feedback.py",
                    "arc/rule_tweak.py",
                )
            ],
        ]
    )


def _load(directory: Path) -> dict[str, Any]:
    saved = json.loads((directory / "campaign.json").read_text())
    state: dict[str, Any] = saved["state"]
    if _digest(state) != saved["digest"] or state["runtime"] != _runtime():
        raise ValueError("campaign_identity_or_runtime_changed")
    return state


def _save(directory: Path, state: dict[str, Any]) -> None:
    _write(directory / "campaign.json", {"digest": _digest(state), "state": state})


def new_round(
    directory: Path,
    db: Database,
    sources: list[str],
    days: int,
    *,
    prepared: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not 1 <= len(sources) <= 50:
        raise ValueError("requires_1_to_50_tasks")
    with _lock(directory):
        state: dict[str, Any] = (
            _load(directory)
            if (directory / "campaign.json").exists()
            else {"runtime": _runtime(), "rounds": []}
        )
        rounds = state["rounds"]
        if rounds and rounds[-1]["sources"] == sources and rounds[-1]["days"] == days:
            return {"round": len(rounds), "status": "already_frozen"}
        if rounds:
            last = rounds[-1]
            if not last.get("next_rule"):
                raise ValueError("no_failure_derived_successor")
            incumbent, challenger = last["current"], last["next_rule"]
        else:
            incumbent, challenger = initial_rules()
        tasks = prepared or [freeze_task(db, source, days) for source in sources]
        validate_fresh([t for r in rounds for t in r["tasks"]], tasks)
        if rounds and last.get("promoted"):
            known = max(
                p[name]["paper_known_at"][:10]
                for p in last["pairs"]
                for name in ("incumbent", "challenger")
            )
            if any(t["cutoff"] <= known for t in tasks):
                raise ValueError("successor_predates_paper_evidence")
        rounds.append(
            {
                "sources": sources,
                "days": days,
                "tasks": tasks,
                "incumbent": incumbent,
                "challenger": challenger,
                "pairs": [],
                "status": "frozen",
            }
        )
        _save(directory, state)
        return {
            "round": len(rounds),
            "status": "frozen",
            "current": incumbent["id"],
            "challenger": challenger["id"],
            "cases": challenger["cases"],
        }


def _result(controller: ARCController) -> dict[str, Any]:
    p = controller.projection
    goal = p.goal
    assert goal is not None
    result: dict[str, Any] = {
        "mission": controller.mission_id,
        "outcome": "unknown",
        "state": p.state,
        "budget": goal.budget.model_dump(),
        "paper": "unknown",
    }
    final = [r for r in p.self_test_records if r.get("purpose") == "final"]
    if not final:
        result["reason"] = next(
            (
                e.payload.get("reason")
                for e in reversed(p.events)
                if e.event_type == "operator_needed"
            ),
            "no_final_receipt",
        )
        return result
    receipt = final[-1]
    candidate = next((a for a in p.attempts if a.attempt_id == receipt.get("attempt_id")), None)
    metrics = receipt.get("metrics") or {}
    base = p.avo.get("baseline_final") or {}
    comparison = compare_backtests(metrics, base)
    evidence = metrics.get("comparison_evidence")
    if not candidate or not evidence or comparison.get("reason") or not receipt.get("backtest_id"):
        return {**result, "reason": "missing_or_unmatched_sealed_evidence"}
    changes = candidate.strategy_spec.get("parameter_changes", {})
    if len(changes) != 1:
        return {**result, "reason": "ambiguous_change"}
    net = _fraction(metrics, fractions=("net_return",), percentages=("total_return_pct",))
    dd = _fraction(metrics, fractions=("max_drawdown",), percentages=("max_drawdown_pct",))
    trades = _number(metrics, "trades", "trade_count")
    if net is None or dd is None or trades is None or not base.get("backtest_id"):
        return {**result, "reason": "missing_objective_metrics"}
    window = goal.research_windows
    assert window is not None
    dates = [day.isoformat() for day in window.window("final")]
    if [evidence.get("start_date"), evidence.get("end_date")] != dates:
        return {**result, "reason": "sealed_window_changed"}
    passed = (
        trades > 0
        and net > float(comparison["net_return"])
        and (abs(dd) <= float(comparison["max_drawdown"]))
    )
    key = next(iter(changes))
    return {
        **result,
        "outcome": "passed" if passed else "failed",
        "strict_gate_passed": receipt["passed"],
        "dimension": parameter_dimension(key),
        "change": changes,
        "backtest_id": receipt["backtest_id"],
        "baseline_id": base["backtest_id"],
        "strategy_id": receipt.get("bitpro_strategy_id"),
        "reason": receipt.get("reasons"),
        "evidence": evidence,
        "reference": [comparison["net_return"], comparison["max_drawdown"]],
        "metrics": {
            k: metrics.get(k)
            for k in (
                "net_return",
                "total_return_pct",
                "max_drawdown",
                "max_drawdown_pct",
                "trade_count",
                "trades",
            )
        },
    }


def _arm(
    task: dict[str, Any], rule: dict[str, Any], experiments: ARCSelfTestService | None
) -> tuple[dict[str, Any], bool]:
    goal = ARCGoalV1.model_validate(task["goal"])
    ctx = goal.evolution_context
    assert ctx is not None
    ctx["policy_pair_seed"] = task["identity"]
    ctx["research_policy_id"] = rule["id"]
    ctx["research_key_votes"] = rule["key_votes"]
    ctx["research_stable_key_order"] = rule["use_history"]
    ctx["research_direction_order"] = _priority(rule, task)
    ident = "policy_" + _digest([task, rule["id"]])[:40]
    ctrl = get_controller(ident)
    if ctrl is None:
        ctrl = ARCController(mission_id=ident, goal=goal)
        save_mission(ctrl)
    if needs_research(ctrl.projection):
        run_avo_research(ident, experiments=experiments)
    result = _result(ctrl)
    pending = result["outcome"] == "unknown" and (
        needs_research(ctrl.projection)
        or ctrl.projection.state == "validating"
        and bool(ctrl.projection.avo.get("backtest_waiting"))
    )
    return {**result, "policy": rule["id"]}, pending


def _paper(db: Database, parent: str, result: dict[str, Any]) -> None:
    if not result.get("strategy_id"):
        return
    with db.session() as session:
        row = session.get(ArcForwardOutcome, outcome_id("bitpro", parent, result["strategy_id"]))
        if row is not None and row.ended_at and row.evidence_sha256:
            result.update(
                paper=row.verdict,
                paper_evidence=row.evidence_sha256,
                paper_outcome_id=row.id,
                paper_known_at=max(row.ended_at, row.created_at, row.updated_at).isoformat(),
            )


def run_round(
    directory: Path, db: Database, *, experiments: ARCSelfTestService | None = None
) -> dict[str, Any]:
    """Dedicated CLI only: isolated journals share no worker or Paper approval authority."""
    with _lock(directory):
        state = _load(directory)
        trial = state["rounds"][-1]
        if trial["status"] == "complete":
            # Paper may settle after the backtest. Refresh only the still-current round;
            # never re-run an arm or rewrite the parent of an already-frozen successor.
            for task, settled_pair in zip(trial["tasks"], trial["pairs"], strict=True):
                for name in ("incumbent", "challenger"):
                    _paper(
                        db,
                        task["goal"]["evolution_context"]["source_strategy_id"],
                        settled_pair[name],
                    )
            _settle(trial)
            _save(directory, state)
            return brief(trial)
        if any(date.fromisoformat(t["end"]) >= datetime.now(UTC).date() for t in trial["tasks"]):
            return {"status": "waiting_for_closed_window"}
        journal = Database(f"sqlite:///{(directory / 'research.sqlite').resolve()}")
        journal.create_all()
        reset_runtime()
        configure_store(journal)
        pairs = []
        pending = False
        try:
            for task in trial["tasks"]:
                pair: dict[str, Any] = {
                    "task": task["source"],
                    "parent": task["goal"]["evolution_context"]["source_strategy_id"],
                }
                names = ["incumbent", "challenger"]
                if int(task["identity"][-1], 16) % 2:
                    names.reverse()
                for name in names:
                    arm, waiting = _arm(task, trial[name], experiments)
                    _paper(db, task["goal"]["evolution_context"]["source_strategy_id"], arm)
                    pair[name] = arm
                    pending |= waiting
                a, b = pair["incumbent"], pair["challenger"]
                pair["comparable"] = bool(
                    a.get("evidence")
                    and a["evidence"] == b.get("evidence")
                    and a["reference"] == b.get("reference")
                )
                pairs.append(pair)
        finally:
            configure_store(None)
            reset_runtime()
            journal.engine.dispose()
        trial["pairs"] = pairs
        trial["status"] = "pending" if pending else "complete"
        if not pending:
            _settle(trial)
        _save(directory, state)
        return brief(trial)


def _settle(trial: dict[str, Any]) -> None:
    pairs = trial["pairs"]
    # A backtest-only win can teach a rule but cannot replace the current policy.
    wins = sum(
        p["comparable"]
        and p["challenger"]["outcome"] == "passed"
        and p["incumbent"]["outcome"] == "failed"
        and p["challenger"]["paper"] == "won"
        and p["incumbent"]["paper"] in {"lost_exam", "lost_futility"}
        for p in pairs
    )
    promoted = len({p["parent"] for p in pairs}) >= 2 and wins == len(pairs)
    trial["current"] = trial["challenger"] if promoted else trial["incumbent"]
    trial["next_rule"] = learn_rule(trial["current"], pairs)
    trial["promoted"] = promoted
    trial["scorecard"] = {
        "registered": len(pairs),
        "comparable": sum(p["comparable"] for p in pairs),
        "paper_qualified_pairs": wins,
        **{
            name: dict(Counter(p[name]["outcome"] for p in pairs))
            for name in ("incumbent", "challenger")
        },
    }


def brief(trial: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in trial.items() if k not in {"tasks", "sources"}}


def publish_policy(directory: Path, db: Database, *, rollback: bool) -> dict[str, Any]:
    """Explicit operator action, compare-and-swap on current policy and config revision."""
    from hypertrade.arc.evolution import EvolutionConfig, EvolutionService, ResearchDirectionPolicy

    with _lock(directory):
        rounds = _load(directory)["rounds"]
        trial = (
            next((r for r in reversed(rounds) if r.get("promoted")), {}) if rollback else rounds[-1]
        )
        if not trial.get("promoted"):
            raise ValueError("no_paper_qualified_promotion")
        old, new = trial["incumbent"], trial["current"]
        if rollback:
            old, new = new, old
        service = EvolutionService(db)
        state = service.status()
        config = EvolutionConfig.model_validate(state["config"])
        if config.target_id != "bitpro":
            raise ValueError("research_policy_target_mismatch")
        active = config.research_direction_policy
        active_id = active.id if active else initial_rules()[0]["id"]
        if active_id == new["id"]:
            return {"status": "already_applied", "policy": active_id}
        if active_id != old["id"]:
            raise ValueError("active_research_policy_changed")
        replacement = (
            ResearchDirectionPolicy(
                id=new["id"],
                priority=new["priority"],
                use_history=new["use_history"],
                key_votes=new["key_votes"],
            )
            if new["priority"] or new["key_votes"]
            else None
        )
        config.research_direction_policy = replacement
        mode = "rollback" if rollback else "activate"
        updated = service.configure(
            config, revision=state["revision"], actor=f"research-policy:{mode}:{new['id'][:12]}"
        )
        return {"status": mode, "policy": new["id"], "revision": updated["revision"]}


def cycle(
    directory: Path,
    db: Database,
    first: list[str],
    fresh: list[str],
    days: int,
    *,
    experiments: ARCSelfTestService | None = None,
) -> dict[str, Any]:
    """Pre-register both cohorts. On retry continue only the pending journalled action."""
    with _lock(directory):
        path = directory / "cohorts.json"
        control = {"first": first, "fresh": fresh, "days": days, "runtime": _runtime()}
        if path.exists():
            manifest = json.loads(path.read_text())
            body = manifest["body"]
            if manifest["digest"] != _digest(body) or body["control"] != control:
                raise ValueError("cohorts_changed")
        else:
            if (directory / "campaign.json").exists():
                raise ValueError("cycle_requires_new_campaign")
            if not all(1 <= len(group) <= 50 for group in (first, fresh)):
                raise ValueError("requires_two_bounded_cohorts")
            body = {
                "control": control,
                "tasks": [
                    [freeze_task(db, source, days) for source in group] for group in (first, fresh)
                ],
            }
            validate_fresh([], body["tasks"][0])
            validate_fresh(body["tasks"][0], body["tasks"][1])
            _write(path, {"digest": _digest(body), "body": body})
    # Serialize drivers across the sequence without holding the journal lock recursively.
    with _lock(directory / "driver"):
        for index, sources in enumerate((first, fresh)):
            if (directory / "campaign.json").exists():
                rounds = _load(directory)["rounds"]
                if len(rounds) > index + 1:
                    continue
                if index and not rounds[0].get("next_rule"):
                    return {"status": "no_failure_derived_successor", "first": brief(rounds[0])}
            new_round(directory, db, sources, days, prepared=body["tasks"][index])
            report = run_round(directory, db, experiments=experiments)
            if report["status"] != "complete":
                return {"round": index + 1, **report}
        rounds = _load(directory)["rounds"]
        return {"status": "complete", "first": brief(rounds[0]), "fresh": brief(rounds[1])}


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["cycle", "freeze", "run", "status", "activate", "rollback"]
    )
    parser.add_argument("directory", type=Path)
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--fresh-source", action="append", default=[])
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    if args.action == "status":
        result = brief(_load(args.directory)["rounds"][-1])
    else:
        db = Database(get_settings().database_url)
        try:
            if args.action == "cycle":
                result = cycle(args.directory, db, args.source, args.fresh_source, args.days)
            elif args.action == "freeze":
                result = new_round(args.directory, db, args.source, args.days)
            elif args.action == "run":
                result = run_round(args.directory, db)
            else:
                result = publish_policy(args.directory, db, rollback=args.action == "rollback")
        finally:
            db.engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
