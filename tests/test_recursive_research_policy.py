from copy import deepcopy

import pytest
from hypertrade.evals import research_policy as policy
from test_source_variant_avo import source_variant_mission  # noqa: F401


def pair(task, failed, passed):
    return {
        "task": task,
        "incumbent": {"dimension": failed, "outcome": "failed", "backtest_id": task + "_a"},
        "challenger": {"dimension": passed, "outcome": "passed", "backtest_id": task + "_b"},
        "comparable": True,
    }


def test_rule_is_derived_from_specific_failures_and_bound_to_current_version():
    current = policy.initial_rules()[0]
    samples = [pair("t1", "signal_period", "risk_exit")]
    child = policy.learn_rule(current, samples)
    assert child["parent"] == current["id"]
    assert child["priority"][0] == "risk_exit"
    assert child["cases"][0]["losing_backtest"] == "t1_a"
    assert child["cases"][0]["winning_backtest"] == "t1_b"
    assert child == policy.learn_rule(current, samples)
    other = policy.learn_rule(current, [pair("t2", "risk_exit", "filter_sizing")])
    assert other["priority"][0] == "filter_sizing" and other["id"] != child["id"]
    unknown = deepcopy(samples)
    unknown[0]["comparable"] = False
    assert policy.learn_rule(current, unknown) is None


def test_followup_rejects_relabelled_or_overlapping_tasks():
    first = [{"source": "m1", "identity": "i1", "cutoff": "2026-09-01", "end": "2026-09-10"}]
    fresh = {"source": "m2", "identity": "i2", "cutoff": "2026-09-11", "end": "2026-09-20"}
    policy.validate_fresh(first, [fresh])
    for change in ({"source": "m1"}, {"identity": "i1"}, {"cutoff": "2026-09-10"}):
        with pytest.raises(ValueError):
            policy.validate_fresh(first, [{**fresh, **change}])


def test_two_rounds_run_through_avo_and_bitpro_adapter(tmp_path, source_variant_mission):  # noqa: F811
    from datetime import UTC, datetime

    from hypertrade.arc.evolution_models import ArcForwardOutcome
    from hypertrade.arc.rule_tweak import parameter_dimension, parameter_neighbours
    from hypertrade.arc.self_test import ARCSelfTestService
    from hypertrade.db import ArcMissionEvent, Database
    from test_arc_selection_bias import stats
    from test_source_variant_avo import MockSelfTestClient

    class SealedClient(MockSelfTestClient):
        def backtest_start_job(self, **args):
            receipt = super().backtest_start_job(**args)
            variant = self.variant_created[args["strategy_id"] - 9001]["parameter_changes"]
            dim = parameter_dimension(next(iter(variant))) if variant else None
            receipt["metrics"].update(
                net_return={None: 0.02, "risk_exit": 0.1}.get(dim, -0.1),
                return_statistics=stats(),
            )
            receipt["job"].update(
                status="completed",
                strategy_input_snapshot={
                    "runtime_sha256": "e" * 64,
                    "cost_policy_hash": "c" * 64,
                    "initial_capital": args["initial_capital"],
                    "symbols": [args["symbol"]],
                    "timeframes": [args["timeframe"]],
                    "start_date": args["start_date"],
                    "end_date": args["end_date"],
                },
            )
            return receipt

    db = Database(f"sqlite:///{tmp_path / 'source.sqlite'}")
    db.create_all()
    goal = source_variant_mission.projection.goal.model_dump(mode="json")
    ctx = goal["evolution_context"]
    params = ctx["variant_policy"]["authorized_parameters"]
    params.append({"name": "stop_loss", "type": "number", "min": 0.01, "max": 0.2})
    ctx["baseline"]["strategy_spec"]["baseline_config"]["stop_loss"] = 0.08
    for i in range(1, 28):
        stamp = datetime(2026, 1, i, tzinfo=UTC)
        with db.session() as session:
            session.add(
                ArcMissionEvent(
                    mission_id=f"m{i}",
                    seq=1,
                    event_id=f"e{i}",
                    event_type="goal_compiled",
                    created_at=stamp,
                    event_json={"payload": {"goal": goal}},
                )
            )
    root = tmp_path / "trial"

    # Exercise two distinct directions; the unchanged incumbent rotates its starting point.
    def eligible(i):
        task = policy.freeze_task(db, f"m{i}", 2)
        changes = parameter_neighbours(
            ctx["variant_policy"],
            ctx["baseline"]["strategy_spec"]["baseline_config"],
            seed=task["identity"],
        )
        return parameter_dimension(next(iter(changes[0]))) != "risk_exit"

    old = next(f"m{i}" for i in range(1, 10) if eligible(i))
    new = next(f"m{i}" for i in range(16, 27) if eligible(i))
    client = SealedClient()
    service = ARCSelfTestService(client=client)
    first = policy.new_round(root, db, [old], 2)
    result = policy.run_round(root, db, experiments=service)
    assert result["pairs"][0]["comparable"], result
    child = result["next_rule"]
    assert child["cases"][0]["task"] == old
    assert child["parent"] == first["current"]
    assert result["promoted"] is False
    assert policy.run_round(root, db, experiments=service) == result
    before = len(client.backtests_started)
    second = policy.new_round(root, db, [new], 2)
    assert second["challenger"] == child["id"]
    assert second["current"] == first["current"]
    fresh = policy.run_round(root, db, experiments=service)
    assert fresh["pairs"][0]["task"] == new and fresh["pairs"][0]["comparable"]
    assert fresh["pairs"][0]["challenger"]["dimension"] == "risk_exit"
    assert fresh["pairs"][0]["incumbent"]["dimension"] != "risk_exit"
    assert len(client.backtests_started) > before
    assert fresh["pairs"][0]["challenger"]["paper"] == "unknown"
    with db.session() as session:
        assert session.query(ArcForwardOutcome).count() == 0
    run = policy.cycle(tmp_path / "automatic", db, [old], [new], 2, experiments=service)
    assert run["status"] == "complete"
    assert run["fresh"]["challenger"] == run["first"]["next_rule"]
    assert run["fresh"]["scorecard"]["comparable"] == 1
    before = len(client.backtests_started)
    rerun = policy.cycle(tmp_path / "automatic", db, [old], [new], 2, experiments=service)
    assert rerun == run and len(client.backtests_started) == before
    with pytest.raises(ValueError, match="cohorts_changed"):
        policy.cycle(tmp_path / "automatic", db, [new], [old], 2, experiments=service)
    with pytest.raises(ValueError, match="no_paper_qualified"):
        policy.publish_policy(root, db, rollback=False)
    db.engine.dispose()


def test_paper_promotion_and_rollback_require_distinct_parents_and_stable_revision(tmp_path):
    from hypertrade.arc.evolution import EvolutionConfig, EvolutionService
    from hypertrade.db import Database

    db = Database(f"sqlite:///{tmp_path / 'control.sqlite'}")
    db.create_all()
    a, b = policy.initial_rules()
    rows = [pair("t1", "signal_period", "risk_exit"), pair("t2", "signal_period", "risk_exit")]
    trial = {"incumbent": a, "challenger": b, "pairs": rows}
    for row in rows:
        row["incumbent"]["paper"] = "lost_exam"
        row["challenger"]["paper"] = "won"
        row["parent"] = 101
    policy._settle(trial)
    assert not trial["promoted"]
    rows[1]["parent"] = 102
    policy._settle(trial)
    assert trial["promoted"]
    policy._save(tmp_path, {"rounds": [trial], "runtime": policy._runtime()})
    service = EvolutionService(db)
    service.configure(EvolutionConfig(enabled=False), revision=0, actor="test")
    assert policy.publish_policy(tmp_path, db, rollback=False)["status"] == "activate"
    assert not service.status()["config"]["enabled"]
    assert policy.publish_policy(tmp_path, db, rollback=False)["status"] == "already_applied"
    assert policy.publish_policy(tmp_path, db, rollback=True)["status"] == "rollback"
    assert service.status()["config"]["research_direction_policy"] is None
    db.engine.dispose()


def test_failure_selects_a_different_key_even_within_same_direction():
    incumbent, _ = policy.initial_rules()
    row = pair("same-dimension", "signal_period", "signal_period")
    row["incumbent"]["change"] = {"fast_window": 10}
    row["challenger"]["change"] = {"slow_window": 25}
    learned = policy.learn_rule(incumbent, [row])
    assert learned["key_votes"] == {"slow_window": 1, "fast_window": -1}
    assert learned["cases"][0]["losing_key"] == "fast_window"
