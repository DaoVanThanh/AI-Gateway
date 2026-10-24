"""Hermetic tests for ops/rollout/cutover.py: no Docker, no network, no database.

Run with:  .venv/Scripts/python.exe -m pytest ops/rollout/test_cutover.py -q -p no:randomly
The live rehearsal against an isolated staging project is test_rollout_staged.py (opt-in).
"""
import dataclasses
import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("cutover", ROOT / "ops/rollout/cutover.py")
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture(autouse=True)
def no_subprocess(monkeypatch):
    """Anything that would spawn docker fails the test: these paths must refuse before touching a container."""
    def boom(*args, **kwargs):
        raise AssertionError(f"subprocess started: {args[0][:3]}")
    monkeypatch.setattr(cutover.subprocess, "run", boom)
    monkeypatch.setattr(cutover, "ALLOW_PRODUCTION", False)


_runs = iter(range(10_000))


def journal(tmp_path, **values):
    j = cutover.Journal(tmp_path / f"run{next(_runs)}")
    j.set(run_id="20261019T120000", **values)
    return j


def profile():
    return cutover.Profile("stage", "gateway-rollout-drill", [], Path("env"), "gw", "edge", 1, 2, "public", [], Path("config"))


# ------------------------------------------------------------- production ----

def test_production_needs_the_explicit_flag_and_starts_nothing(capsys):
    assert cutover.main(["--target", "prod", "status"]) == 3
    assert "without --allow-production" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--port", "4000"], ["--edge-port", "8443"]])
def test_stage_profile_cannot_be_pointed_at_the_production_ports(argv, capsys):
    assert cutover.main([*argv, "status"]) == 3
    assert "production" in capsys.readouterr().err


@pytest.mark.parametrize("project", ["llm-gateway", "everything", "gateway-upgrade-stagefoo/../x"])
def test_stage_target_accepts_only_isolated_staging_projects(project, capsys):
    assert cutover.main(["--project", project, "status"]) == 1
    assert "not an isolated staging project" in capsys.readouterr().err


def test_guard_never_lets_rag_services_be_touched_even_with_the_flag(monkeypatch):
    monkeypatch.setattr(cutover, "ALLOW_PRODUCTION", True)
    for verb in ("stop", "kill", "restart", "rm", "exec", "rename", "update"):
        with pytest.raises(cutover.GateError, match="rag-"):
            cutover.guard(["docker", verb, "rag-ai-orchestrator-api-1"])


def test_guard_blocks_production_mutation_without_the_flag_but_allows_inspection(monkeypatch):
    for name in ("llm-gateway", "pgvector", "redis", "presidio-analyzer"):
        with pytest.raises(cutover.GateError, match="production container"):
            cutover.guard(["docker", "stop", name])
        cutover.guard(["docker", "inspect", "--format", "{{.Id}}", name])
    with pytest.raises(cutover.GateError, match="project llm-gateway"):
        cutover.guard(["docker", "compose", "-p", "llm-gateway", "up", "-d"])
    monkeypatch.setattr(cutover, "ALLOW_PRODUCTION", True)
    cutover.guard(["docker", "stop", "llm-gateway"])


# ------------------------------------------------------- migration safety ----

def test_additive_diff_is_safe_and_destructive_statements_are_named():
    safe = '''-- CreateTable
CREATE TABLE "T" ("id" TEXT NOT NULL);
-- AlterTable
ALTER TABLE "A" ADD COLUMN "x" TEXT, ADD COLUMN "drop_me_not" BIGINT NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX "T_id_key" ON "T"("id");
DROP INDEX "old_idx";
ALTER TABLE "A" ADD CONSTRAINT "fk" FOREIGN KEY ("x") REFERENCES "T"("id") ON DELETE SET NULL ON UPDATE CASCADE;'''
    assert cutover.classify_migration(safe) == (5, [])
    for bad in ('DROP TABLE "T";', 'ALTER TABLE "A" DROP COLUMN "x";', 'ALTER TABLE "A" ALTER COLUMN "x" SET NOT NULL;',
                'ALTER TABLE "A" ALTER COLUMN "x" TYPE INTEGER;', 'DELETE FROM "A";', 'TRUNCATE "A";', 'ALTER TABLE "A" RENAME TO "B";',
                'UPDATE "A" SET x = 1;', 'DROP SCHEMA litellm CASCADE;', 'ALTER TABLE "A" DROP CONSTRAINT "fk";'):
        total, blocked = cutover.classify_migration(safe + "\n" + bad)
        assert total == 6 and len(blocked) == 1, bad


def test_empty_migration_has_no_statements():
    assert cutover.classify_migration("-- This is an empty migration.\n") == (0, [])


def test_recorded_old_to_new_diff_is_additive_apart_from_the_task1_probe_table():
    recorded = ROOT / "ops/migration/prisma-diff-1.77.7-to-1.106.0.sql"  # tracked: the only proof the real diff passes the guard
    assert recorded.is_file(), f"{recorded} is missing: restore it, this check must never be skipped"
    total, blocked = cutover.classify_migration(recorded.read_text(encoding="utf-8"))
    assert total > 150
    assert blocked == ['DROP TABLE "foundation_restore_probe"'], "only the task-1 sentinel table is destructive"


def test_a_dropped_column_is_waived_only_when_it_is_named_and_proven_empty():
    """The statement the 2026-10-22 rehearsal hit: 1.106.0 drops LiteLLM_MCPServerTable.spec_version while adding
    columns, and the guard blocks the whole statement. Past it requires both halves of the evidence: the operator
    names that column, and the live column holds no value. Either half missing and it stays blocked."""
    statement = ('ALTER TABLE "LiteLLM_MCPServerTable" DROP COLUMN "spec_version", '
                 'ADD COLUMN "allow_all_keys" BOOLEAN NOT NULL DEFAULT false, ADD COLUMN "approval_status" TEXT')
    named = {"litellm_mcpservertable.spec_version"}
    assert cutover.waive_dropped_columns([statement], named, lambda t, c: True) == ([], [("LiteLLM_MCPServerTable", "spec_version")])
    assert cutover.waive_dropped_columns([statement], named, lambda t, c: False) == ([statement], [])
    assert cutover.waive_dropped_columns([statement], set(), lambda t, c: True) == ([statement], [])


@pytest.mark.parametrize("statement", [
    'ALTER TABLE "T" DROP COLUMN "a", ALTER COLUMN "b" SET NOT NULL',
    'ALTER TABLE "T" DROP COLUMN "a", DROP CONSTRAINT "fk"',
    'ALTER TABLE "T" DROP COLUMN "a", RENAME COLUMN "b" TO "c"',
    'ALTER TABLE "T" RENAME TO "U"',
    'DROP TABLE "T"',
    'DELETE FROM "T"',
])
def test_the_waiver_covers_dropped_columns_and_nothing_else(statement):
    """Naming a column must not buy anything else in the same statement, and must not reach another kind of statement."""
    everything_named, everything_empty = {"t.a", "t.b", "t.c"}, (lambda t, c: True)
    assert cutover.waive_dropped_columns([statement], everything_named, everything_empty) == ([statement], [])


def test_a_blocked_statement_is_returned_whole_so_a_waiver_cannot_be_fooled_by_truncation():
    """The waiver decides from the statement text, so a shortened one would hide the clause that makes it unsafe."""
    padded = ", ".join(f'ADD COLUMN "c{i}" TEXT' for i in range(20))
    statement = f'ALTER TABLE "T" DROP COLUMN "a", {padded}, ALTER COLUMN "x" SET NOT NULL'
    total, blocked = cutover.classify_migration(statement + ";")
    assert total == 1 and blocked == [statement] and len(blocked[0]) > 140
    assert cutover.waive_dropped_columns(blocked, {"t.a", "t.x"}, lambda t, c: True) == ([statement], [])


def test_unique_keys_are_read_from_the_schema_text():
    schema = '''model A {
  id String @id
  mail String? @unique
  x String
  y String
  @@unique([x, y])
}
model B {
  id String @id
  @@unique([id])
}'''
    assert cutover.parse_unique(schema) == [("A", ["x", "y"]), ("A", ["mail"]), ("B", ["id"])]


# ---------------------------------------------------------------- journal ----

def test_rollback_path_is_chosen_from_the_journal_not_the_operator(tmp_path):
    for phase in ("preflight", "drained", "flushed", "backed_up", "migrating", "migrated", "validated"):
        assert cutover.choose_rollback(journal(tmp_path, phase=phase)) == "pre"
    assert cutover.choose_rollback(journal(tmp_path, phase="open")) == "post"
    assert cutover.choose_rollback(journal(tmp_path, phase="migrated", opened_at="2026-10-19T12:00:00.000000")) == "post", \
        "forward recovery after a failed reopen must still count as post-traffic"


def test_database_swap_needs_zero_new_ledger_rows_or_a_preserved_and_replayed_ledger(tmp_path):
    assert not cutover.ledger_safe(journal(tmp_path))
    assert not cutover.ledger_safe(journal(tmp_path, preserved={"verified": True, "replayed": False}))
    assert not cutover.ledger_safe(journal(tmp_path, preserved={"verified": False, "replayed": True}))
    assert cutover.ledger_safe(journal(tmp_path, preserved={"verified": True, "replayed": True}))
    assert cutover.ledger_safe(journal(tmp_path, delta_zero_verified=True))
    with pytest.raises(cutover.GateError, match="neither provably absent nor preserved"):
        cutover.swap_databases(profile(), journal(tmp_path), "gateway", "gateway_rb_000001")


def test_reopen_refuses_until_every_gate_has_passed(tmp_path):
    j = journal(tmp_path, phase="validated")
    j.d["events"].append({"gate": "drain_raw_closed", "ok": True})
    with pytest.raises(cutover.GateError, match="gates not passed"):
        cutover.cmd_reopen(profile(), j, None)
    assert j.phase == "validated", "a refused reopen must not advance the journal"


def test_a_failed_gate_is_recorded_and_stops_the_run(tmp_path):
    j = journal(tmp_path, phase="drained")
    with pytest.raises(cutover.GateError):
        j.gate("flush_graceful_exit", False, "exit code 137")
    assert j.missing_gates(["flush_graceful_exit"]) == ["flush_graceful_exit"]
    j.gate("flush_graceful_exit", True, "exit code 0")
    assert j.missing_gates(["flush_graceful_exit"]) == [], "the latest result of a gate counts, so a fixed gate can be re-run"
    assert json.loads((j.dir / "journal.json").read_text())["events"][0]["ok"] is False


def test_steps_refuse_to_run_out_of_order(tmp_path):
    p = profile()
    for step, phase in ((cutover.cmd_drain, "drained"), (cutover.cmd_flush, "preflight"), (cutover.cmd_backup, "drained"),
                        (cutover.cmd_migrate, "flushed"), (cutover.cmd_validate, "backed_up"), (cutover.cmd_reopen, "migrated")):
        with pytest.raises(cutover.GateError, match="out of order"):
            step(p, journal(tmp_path, phase=phase), None)


def test_rollback_without_a_finished_preflight_has_nothing_to_restore(tmp_path):
    with pytest.raises(cutover.GateError, match="nothing recorded"):
        cutover.cmd_rollback(profile(), journal(tmp_path, phase="preflight"), None)


# ----------------------------------------------------- evidence arithmetic ----

def test_snapshot_diff_reports_lost_rows_spend_drift_and_foreign_tables():
    before = {"counts": {"A": 2, "B": 0}, "spend": {"A": "1.5"}}
    assert cutover.snapshot_diff(before, {"counts": {"A": 2, "B": 0}, "spend": {"A": "1.5000000001"}}) == []
    assert cutover.snapshot_diff(before, {"counts": {"A": 1, "B": 0}, "spend": {"A": "1.5"}}) == ["A rows 2 -> 1"]
    assert cutover.snapshot_diff(before, {"counts": {"A": 2, "B": 0}, "spend": {"A": "1.4"}})[0].startswith("A spend")
    grown = {"counts": {"A": 2, "B": 0, "NEW": 5}, "spend": {"A": "1.5"}}
    assert cutover.snapshot_diff(before, grown) == ["NEW unexpected table"]
    assert cutover.snapshot_diff(before, grown, allow_new_tables=True) == []


def test_secrets_never_reach_output(monkeypatch):
    cutover.SECRETS.add("hunter2-secret-value")
    text = "postgresql://user:pw@host/db?schema=x sk-abcdefghijkl123 and hunter2-secret-value"
    cleaned = cutover.redact(text)
    assert "pw@" not in cleaned and "abcdefghijkl" not in cleaned and "hunter2" not in cleaned


def test_identifiers_and_timestamps_are_validated_before_reaching_sql():
    for bad in ('x"; DROP', "a b", "1abc", ""):
        with pytest.raises(cutover.GateError):
            cutover.ident(bad)
    assert cutover.ident("gateway_rb_153000") == "gateway_rb_153000"
    with pytest.raises(cutover.GateError):
        cutover.ledger_delta(profile(), "2026-10-19'; DROP TABLE x;--")


def test_required_gates_cover_every_phase_before_traffic_can_reopen():
    prefixes = {gate.split("_")[0] for gate in cutover.REQUIRED_GATES + cutover.EDGE_GATES}
    assert prefixes == {"drain", "flush", "backup", "migrate", "validate"}
    assert "drain_edge_closed" in cutover.EDGE_GATES and "drain_raw_closed" in cutover.REQUIRED_GATES
    assert subprocess is not None


# --------------------------------------------- rollback orchestration order ----

class Steps:
    """Records the order of side effects so the asymmetry between the two rollback paths is asserted, not assumed."""

    def __init__(self, monkeypatch, *, replay_problems=(), delta=None):
        self.calls = []
        record = self.calls.append
        monkeypatch.setattr(cutover, "stop_everything", lambda p, j, grace: record("drain") or j.set(rollback_drain_started="2026-10-19T11:40:00+00:00"))
        monkeypatch.setattr(cutover, "flush_core", lambda *a, **k: record("flush") or {"counts": {}, "spend": {}})
        monkeypatch.setattr(cutover, "do_backup", lambda p, j, label, expect: record(f"backup:{label}") or
                            {"file": "post.dump", "sha256": "x", "at": "2026-10-19T12:00:00.000000"})
        monkeypatch.setattr(cutover, "pg_env", lambda p: {"PGDATABASE": "gateway"})
        monkeypatch.setattr(cutover, "restore_into", lambda p, dump, db: record(f"restore:{dump}") or {"counts": {}, "spend": {}})
        self.replay_kwargs = {}
        def replay(*a, **kwargs):
            self.replay_kwargs = kwargs
            record("replay")
            return {"LiteLLM_SpendLogs": 3}, list(replay_problems)
        monkeypatch.setattr(cutover, "replay_delta", replay)
        monkeypatch.setattr(cutover, "start_old_stack", lambda p, j: record("old-stack") or True)
        monkeypatch.setattr(cutover, "ledger_delta", lambda p, since, **k: delta or {"spend_logs": 0, "keys": 0})
        monkeypatch.setattr(cutover, "snapshot", lambda p, db=None: {"counts": {}, "spend": {}})
        monkeypatch.setattr(cutover, "docker", lambda *a, **k: record("docker:" + a[0]))
        monkeypatch.setattr(cutover, "consumer_state", lambda name: "same")
        monkeypatch.setattr(cutover, "psql", lambda p, sql=None, db=None, stdin=None, **k:
                            record("swap" if stdin and "RENAME TO" in stdin else "sql"))


def cut_journal(tmp_path, **values):
    return journal(tmp_path, backup_at="2026-10-19T11:00:00.000000", backup={"file": "pre.dump"},
                   pre_backup_snapshot={"counts": {}, "spend": {}}, old_compose={"hashes": {}}, consumers={},
                   edge_was_running=True, migrate_started="2026-10-19T11:05:00", **values)


def args(recover=None):
    from types import SimpleNamespace
    return SimpleNamespace(grace=1, settle=0, recover=recover)


def test_post_traffic_rollback_preserves_first_and_never_restores_without_a_recover_choice(tmp_path, monkeypatch):
    steps = Steps(monkeypatch)
    j = cut_journal(tmp_path, phase="open", opened_at="2026-10-19T11:30:00.000000")
    cutover.cmd_rollback(profile(), j, args())
    assert steps.calls == ["drain", "flush", "backup:post-cutover-ledger"]
    assert j.phase == "post_preserved" and j.d["preserved"]["verified"] and not j.d["preserved"]["replayed"]


def test_old_stack_recovery_replays_before_it_swaps_and_resumes_without_preserving_twice(tmp_path, monkeypatch):
    steps = Steps(monkeypatch)
    j = cut_journal(tmp_path, phase="open", opened_at="2026-10-19T11:30:00.000000")
    cutover.cmd_rollback(profile(), j, args())
    steps.calls.clear()
    cutover.cmd_rollback(profile(), j, args("old-stack"))
    assert steps.calls == ["sql", "restore:pre.dump", "replay", "swap", "old-stack"], "resumed: no second drain, flush or backup"
    assert j.phase == "rolled_back_post" and j.d["preserved"]["replayed"]


def test_a_replay_that_does_not_match_live_blocks_the_swap(tmp_path, monkeypatch):
    steps = Steps(monkeypatch, replay_problems=["LiteLLM_VerificationToken rows since the backup differ"])
    j = cut_journal(tmp_path, phase="open", opened_at="2026-10-19T11:30:00.000000")
    with pytest.raises(cutover.GateError, match="rollback_replay_verified"):
        cutover.cmd_rollback(profile(), j, args("old-stack"))
    assert "swap" not in steps.calls and "old-stack" not in steps.calls
    assert j.phase == "post_preserved", "the ledger stays preserved and admission stays closed"


def test_forward_recovery_keeps_the_database_and_rebaselines_validation(tmp_path, monkeypatch):
    steps = Steps(monkeypatch)
    j = cut_journal(tmp_path, phase="open", opened_at="2026-10-19T11:30:00.000000")
    cutover.cmd_rollback(profile(), j, args("forward"))
    assert "restore:pre.dump" not in steps.calls and "swap" not in steps.calls
    assert j.phase == "migrated" and j.d["validation_since"] == "2026-10-19T12:00:00.000000"


def test_pre_traffic_rollback_refuses_when_ledger_rows_exist_and_restores_nothing(tmp_path, monkeypatch):
    steps = Steps(monkeypatch, delta={"spend_logs": 2, "keys": 0})
    j = cut_journal(tmp_path, phase="validated")
    with pytest.raises(cutover.GateError, match="rollback_ledger_untouched"):
        cutover.cmd_rollback(profile(), j, args())
    assert not any(c.startswith("restore") or c == "swap" for c in steps.calls)


def test_pre_traffic_rollback_restores_without_a_replay_and_then_starts_the_old_stack(tmp_path, monkeypatch):
    steps = Steps(monkeypatch)
    j = cut_journal(tmp_path, phase="validated")
    cutover.cmd_rollback(profile(), j, args())
    assert steps.calls == ["drain", "sql", "restore:pre.dump", "swap", "old-stack", "docker:start"]
    assert j.phase == "rolled_back_pre" and j.d["delta_zero_verified"]


def test_pre_traffic_rollback_before_any_migration_leaves_the_database_alone(tmp_path, monkeypatch):
    steps = Steps(monkeypatch)
    j = cut_journal(tmp_path, phase="backed_up")
    del j.d["migrate_started"]
    cutover.cmd_rollback(profile(), j, args())
    assert steps.calls == ["drain", "old-stack", "docker:start"]


def test_pre_traffic_rollback_with_no_migration_ignores_ledger_rows_because_it_restores_nothing(tmp_path, monkeypatch):
    """What stopped the 2026-10-22 rehearsal: the migration was refused, so nothing had been altered, yet rows
    written after the backup failed a gate that guards a restore this path never performs, and the rollback
    stopped with admission closed. The guarantee belongs to the branch that restores."""
    steps = Steps(monkeypatch, delta={"spend_logs": 5, "keys": 0})
    j = cut_journal(tmp_path, phase="backed_up")
    del j.d["migrate_started"]
    cutover.cmd_rollback(profile(), j, args())
    assert steps.calls == ["drain", "old-stack", "docker:start"]
    assert j.phase == "rolled_back_pre"


def test_a_user_joining_a_team_made_after_the_cutover_is_not_an_operator_changing_policy():
    """What stopped the post-traffic rollback: creating a team on the new stack appends its id to an existing user
    row, so a guard comparing the raw array read ordinary post-cutover work as changed permissions and refused the
    recovery. Membership is compared only over teams the restored side knows; every other column is compared whole."""
    sql = cutover.policy_guard("litellm", "LiteLLM_UserTable", "user_id", ["teams", "models"])
    assert sql.count('x IN (SELECT "team_id" FROM "litellm"."LiteLLM_TeamTable")') == 2, "both sides, or the filter proves nothing"
    assert 't."models"' in sql and 'r."models"' in sql and 't."teams"' not in sql.replace('unnest(coalesce(t."teams"', "")
    plain = cutover.policy_guard("litellm", "LiteLLM_TeamTable", "team_id", ["models"])
    assert 'LiteLLM_TeamTable" t JOIN' in plain and "unnest" not in plain, "only a user's teams array needs it"


def test_the_replay_guard_skips_the_rows_the_cutover_made_itself():
    """The validation team and key are this tool's own footprint, never the operator's doing; the ledger delta
    already skips them. With nothing to skip the guard carries no exclusion at all."""
    skipped = cutover.policy_guard("litellm", "LiteLLM_TeamTable", "team_id", ["models"], ["team-9", "team-7"])
    assert """t."team_id" <> ALL (ARRAY['team-9', 'team-7']::text[])""" in skipped
    assert "<> ALL" not in cutover.policy_guard("litellm", "LiteLLM_TeamTable", "team_id", ["models"], [])


def test_an_identifier_the_tool_did_not_write_never_reaches_the_guard():
    """The ids come from the journal, so they are checked there rather than trusted into the SQL."""
    with pytest.raises(cutover.GateError, match="identifier"):
        cutover.sql_text_array(["team-1", "'; DROP TABLE x; --"])
    assert cutover.sql_text_array(["a" * 64]) == f"ARRAY['{'a' * 64}']::text[]"


def test_the_replay_is_told_which_rows_the_cutover_made_itself(tmp_path, monkeypatch):
    """Recording the validation team beside its key is only useful if the recovery actually passes both along."""
    steps = Steps(monkeypatch)
    j = cut_journal(tmp_path, phase="open", opened_at="2026-10-19T11:30:00.000000",
                    validation_keys=["b" * 64], validation_teams=["team-validation"])
    cutover.cmd_rollback(profile(), j, args())
    cutover.cmd_rollback(profile(), j, args("old-stack"))
    assert steps.replay_kwargs["ignore"] == {"LiteLLM_VerificationToken": ["b" * 64], "LiteLLM_TeamTable": ["team-validation"]}


def test_duplicate_check_ignores_null_keys_because_unique_indexes_do():
    sql = cutover.duplicate_sql("public", "LiteLLM_TeamTable", ["model_id"])
    assert '"model_id" IS NOT NULL' in sql and sql.count("IS NOT NULL") == 1
    both = cutover.duplicate_sql("litellm", "T", ["a", "b"])
    assert '"a" IS NOT NULL AND "b" IS NOT NULL' in both and 'GROUP BY "a", "b" HAVING count(*) > 1' in both
    with pytest.raises(cutover.GateError):
        cutover.duplicate_sql("public", "T", ['a"; DROP TABLE x; --'])


# ------------------------------------------- smoke gate and its ledger footprint ----

def test_the_smoke_gate_is_required_before_traffic_can_reopen(tmp_path):
    assert "validate_smoke_embedding" in cutover.REQUIRED_GATES
    j = journal(tmp_path, phase="validated")
    for gate in cutover.REQUIRED_GATES + cutover.EDGE_GATES:
        if gate != "validate_smoke_embedding":
            j.d["events"].append({"gate": gate, "ok": True})
    with pytest.raises(cutover.GateError, match="validate_smoke_embedding"):
        cutover.cmd_reopen(profile(), j, None)
    assert j.phase == "validated"


def test_ledger_delta_excludes_only_the_validation_key_the_tool_created_in_both_ledger_tables(monkeypatch):
    seen, ours = [], "ab" * 32
    monkeypatch.setattr(cutover, "psql", lambda p, sql=None, **k: seen.append(sql) or "{}")
    cutover.ledger_delta(profile(), "2026-10-19T11:00:00.000000", exclude_keys=[ours])
    cutover.ledger_delta(profile(), "2026-10-19T11:00:00.000000")
    assert seen[0].count(f"NOT IN ('', '{ours}')") == 2, "spend logs and the daily user table (which has no team column) both skip it"
    assert seen[1].count("NOT IN (''))") == 2, "with no validation key recorded, every spend row since the backup counts"
    with pytest.raises(cutover.GateError, match="bad key hash"):
        cutover.ledger_delta(profile(), "2026-10-19T11:00:00.000000", exclude_keys=["x'); drop it;--"])


def test_pre_traffic_rollback_passes_the_recorded_validation_key_to_the_ledger_proof(tmp_path, monkeypatch):
    steps = Steps(monkeypatch)
    given = []
    monkeypatch.setattr(cutover, "ledger_delta", lambda p, since, exclude_keys=(): given.append(list(exclude_keys)) or {"spend_logs": 0})
    cutover.cmd_rollback(profile(), cut_journal(tmp_path, phase="validated", validation_keys=["cd" * 32]), args())
    assert given == [["cd" * 32]], "validation's own smoke rows must not make a clean pre-traffic rollback refuse"
    assert "swap" in steps.calls


def test_rollback_target_must_be_a_present_image_other_than_the_target():
    assert cutover.old_stack_ok("sha256:old", "sha256:new", False)
    assert not cutover.old_stack_ok("sha256:new", "sha256:new", False), "production with a forgotten --old-compose-dir renders the new image"
    assert cutover.old_stack_ok("sha256:new", "sha256:new", True), "a staging rehearsal may reuse the new compose as its old one"
    assert not cutover.old_stack_ok(None, "sha256:new", False) and not cutover.old_stack_ok(None, "sha256:new", True), "an absent image can never be started"


def test_provider_probes_are_refused_by_the_config_gate_and_the_tool_never_calls_broad_health():
    assert "validate_no_provider_probes" in cutover.REQUIRED_GATES
    assert cutover.provider_probe_free("general_settings:\n  background_health_checks: false\n")
    assert cutover.provider_probe_free("general_settings: {}\n# background_health_checks: true\n"), "a commented line is not a setting"
    for on in ("true", "True", "yes", "1"):
        assert not cutover.provider_probe_free(f"general_settings:\n  background_health_checks: {on}\n")
    # /health with no suffix probes every model: only the liveliness and readiness endpoints may ever be requested.
    source = (ROOT / "ops/rollout/cutover.py").read_text(encoding="utf-8")
    assert source.count("/health") >= 4 and not re.findall(r"/health(?!/liveliness|/readiness)", source)


def test_journal_save_survives_a_transient_windows_rename_lock(tmp_path, monkeypatch):
    real, refusals = cutover.os.replace, []

    def flaky(src, dst):
        if len(refusals) < 3:
            refusals.append(src)
            raise PermissionError(5, "Access is denied")
        return real(src, dst)

    monkeypatch.setattr(cutover.os, "replace", flaky)
    monkeypatch.setattr(cutover.time, "sleep", lambda s: None)
    j = journal(tmp_path, phase="drained")
    assert len(refusals) == 3 and json.loads((j.dir / "journal.json").read_text())["phase"] == "drained"
    monkeypatch.setattr(cutover.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError(5, "locked")))
    with pytest.raises(PermissionError):
        j.set(phase="flushed")


def test_the_staging_mock_and_production_have_different_embedding_dimensions():
    stage = cutover.make_profile(cutover.parser().parse_args(["status"]))
    assert stage.embed_dims == 1536 and profile().embed_dims == 1024


# --------------------------------------------- the schema the SQL runs in ----

class FakeSubprocess:
    """subprocess.run stand-in that records every call: no container, no database."""

    def __init__(self, monkeypatch):
        self.calls = []
        monkeypatch.setattr(cutover.subprocess, "run", self.run)
        monkeypatch.setattr(cutover.atexit, "register", lambda *a, **k: None)  # pg_helper would `docker rm` at interpreter exit
        monkeypatch.setattr(cutover, "_helpers", set())

    def run(self, argv, input=None, env=None, **kwargs):
        added = {k: v for k, v in (env or {}).items() if os.environ.get(k) != v}  # only what the tool set: never echo the host's environment
        self.calls.append(SimpleNamespace(argv=list(argv), stdin=(input or b"").decode(), env=added))
        return subprocess.CompletedProcess(argv, 0, b"{}", b"")

    def psql(self):
        return [c for c in self.calls if "psql" in c.argv]


def carries(call, schema):
    """Whether a psql session tells PostgreSQL which schema unqualified names mean: PGOPTIONS, or SET search_path first."""
    first = re.match(r'\s*SET\s+search_path\s+TO\s+"?(\w+)"?\s*;', call.stdin, re.I)
    return f"PGOPTIONS=-c search_path={schema}" in call.argv or bool(first and first.group(1) == schema)


def schema_profile(monkeypatch, target, schema):
    monkeypatch.setattr(cutover, "service_env", lambda p, service: {"POSTGRES_USER": "u", "POSTGRES_PASSWORD": "stage-pw-0001",
                                                                   "POSTGRES_DB": "gateway", "LITELLM_IMAGE": "image"})
    for key, value in (("DB_USER", "u"), ("DB_PASSWORD", "prod-pw-0001"), ("DB_DATABASE", "gateway")):
        monkeypatch.setenv(key, value)
    return dataclasses.replace(profile(), target=target, schema=schema)


SCHEMAS = [("stage", "public"), ("prod", "litellm")]


@pytest.mark.parametrize("target, schema", SCHEMAS)
def test_every_psql_session_resolves_names_in_the_profiles_schema(monkeypatch, target, schema):
    sub = FakeSubprocess(monkeypatch)
    p = schema_profile(monkeypatch, target, schema)
    cutover.psql(p, "SELECT count(*) FROM pg_class")
    cutover.psql(p, None, stdin='DROP INDEX "LiteLLM_PromptTable_prompt_id_key";', flags=["--single-transaction"])
    cutover.psql(p, 'CREATE DATABASE "scratch"', db="postgres")
    assert len(sub.psql()) == 3 and all(carries(c, schema) for c in sub.psql())


@pytest.mark.parametrize("target, schema", SCHEMAS)
def test_the_migration_script_is_applied_in_the_profiles_schema(tmp_path, monkeypatch, target, schema):
    """Prisma's diff names no schema, and staging happens to use `public`: production keeps the tables in `litellm`."""
    sub = FakeSubprocess(monkeypatch)
    p = schema_profile(monkeypatch, target, schema)
    script = 'DROP INDEX "LiteLLM_PromptTable_prompt_id_key";\nCREATE TABLE "T" ("id" TEXT NOT NULL);\n'
    diffs = iter([script, "-- This is an empty migration.\n"])
    probe = {"app": cutover.TARGET_SCHEMA_SHA256, "proxy": cutover.TARGET_SCHEMA_SHA256, "client": cutover.TARGET_SCHEMA_SHA256,
             "models": ["T"], "client_missing": [], "schema": ""}
    answers = {"image": cutover.VERIFIED_DIGEST, "run": json.dumps(probe)}
    monkeypatch.setattr(cutover, "docker", lambda *a, **k: SimpleNamespace(stdout=answers.get(a[0], ""), stderr=""))
    monkeypatch.setattr(cutover, "validate_image", lambda image: None)
    monkeypatch.setattr(cutover, "prisma_diff", lambda p: next(diffs))
    monkeypatch.setattr(cutover, "snapshot", lambda p, db=None: {"counts": {}, "spend": {}})
    cutover.cmd_migrate(p, journal(tmp_path, phase="backed_up"), None)
    applied = [c for c in sub.calls if "--single-transaction" in c.argv]
    assert len(applied) == 1 and script in applied[0].stdin, "the script must reach psql exactly once"
    assert carries(applied[0], schema)
    assert all(carries(c, schema) for c in sub.psql()), "no other session may run outside the schema either"


@pytest.mark.parametrize("target, schema", SCHEMAS)
def test_restore_names_the_profiles_schema(tmp_path, monkeypatch, target, schema):
    sub = FakeSubprocess(monkeypatch)
    p = schema_profile(monkeypatch, target, schema)
    monkeypatch.setattr(cutover, "snapshot", lambda p, db=None: {"counts": {}, "spend": {}})
    cutover.restore_into(p, tmp_path / "pre-cutover.dump", "scratch_db")
    restore = next(c for c in sub.calls if "/ops/restore.sh" in c.argv)
    assert restore.env["PGSCHEMA"] == schema and "PGSCHEMA" in restore.argv


def test_gate_and_snapshot_queries_name_the_schema_themselves(monkeypatch):
    seen = []
    monkeypatch.setattr(cutover, "psql", lambda p, sql=None, stdin=None, **k: seen.append(sql or stdin) or "{}")
    p = dataclasses.replace(profile(), schema="litellm")
    cutover.snapshot(p)
    cutover.ledger_marker(p)
    cutover.ledger_delta(p, "2026-10-19T11:00:00.000000")
    cutover.columns_of(p, None)
    cutover.copy_rows(p, "live", "side", "LiteLLM_TeamTable", ["team_id"], "true")
    seen.append(cutover.duplicate_sql("litellm", "LiteLLM_TeamTable", ["model_id"]))
    assert len(seen) == 7
    for sql in seen:
        assert "litellm" in sql and not re.search(r'(?<!\.)"LiteLLM_', sql), f"unqualified table name in: {sql[:90]}"


# ------------------------------------- the spend-flush wait versus the batch tick ----

CONFIG_60 = "general_settings:\n  proxy_batch_write_at: 60           # batch spend-log writes\n"


def config_with(tmp_path, text):
    path = tmp_path / f"config{next(_runs)}.yaml"
    path.write_text(text, encoding="utf-8")
    return dataclasses.replace(profile(), config_file=path)


def test_the_idle_wait_is_derived_from_the_configured_batch_interval(tmp_path):
    assert cutover.quiet_seconds(config_with(tmp_path, CONFIG_60)) == 80, "60 s interval + 5 s jitter + 15 s margin"
    assert cutover.quiet_seconds(config_with(tmp_path, "general_settings:\n  proxy_batch_write_at: 1\n")) == 21
    assert cutover.quiet_seconds(config_with(tmp_path, "general_settings:\n  # proxy_batch_write_at: 600\n")) == 30, "LiteLLM's default is 10 s"
    assert cutover.quiet_seconds(config_with(tmp_path, CONFIG_60), 7) == 7, "--quiet-for stays an explicit override"
    with pytest.raises(cutover.GateError, match="--quiet-for"):
        cutover.quiet_seconds(dataclasses.replace(profile(), config_file=tmp_path / "absent.yaml"))


def test_quiet_for_has_no_fixed_default_and_the_old_image_waiver_is_still_opt_in():
    parse = cutover.parser().parse_args
    assert parse(["drain"]).quiet_for is None and parse(["drain", "--quiet-for", "7"]).quiet_for == 7
    assert parse(["flush"]).accept_old_image_spend_risk is False
    assert parse(["flush", "--accept-old-image-spend-risk"]).accept_old_image_spend_risk is True


def old_image_drain(tmp_path, monkeypatch, marker, *argv):
    """cmd_drain on the old image against a simulated clock and a ledger marker that is a function of elapsed seconds."""
    clock = [0.0]
    monkeypatch.setattr(cutover, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))
    monkeypatch.setattr(cutover, "ledger_marker", lambda p: marker(clock[0]))
    stopped = []
    monkeypatch.setattr(cutover, "drain_core", lambda p, j, tag, grace: stopped.append(clock[0]))
    j = journal(tmp_path, phase="preflight", gateway={"is_target_image": False})
    parsed = cutover.parser().parse_args(["drain", *argv])
    return stopped, lambda: cutover.cmd_drain(config_with(tmp_path, CONFIG_60), j, parsed)


def test_steady_traffic_does_not_pass_the_wait_that_precedes_the_drain(tmp_path, monkeypatch):
    """A batch lands every 60 s while clients keep working: the ledger looks idle 35 s after every tick, yet that much
    completed spend sits in the old image's memory, which it discards when stopped."""
    stopped, drain = old_image_drain(tmp_path, monkeypatch, lambda t: int((t + 10) // 60))
    with pytest.raises(cutover.GateError, match="never idle"):
        drain()
    assert stopped == [], "nothing may be drained while spend can still be queued"


def test_the_drain_waits_a_whole_batch_interval_after_the_last_write(tmp_path, monkeypatch):
    last_write = 170  # batches land at 50, 110 and 170; clients are quiet afterwards
    stopped, drain = old_image_drain(tmp_path, monkeypatch, lambda t: min(int((t + 10) // 60), 3))
    drain()
    assert len(stopped) == 1 and stopped[0] - last_write >= 65, "at least one interval plus the jitter of an idle ledger"


def test_the_old_image_waiver_states_the_configured_interval_and_is_still_required(tmp_path, monkeypatch):
    p = config_with(tmp_path, CONFIG_60)
    monkeypatch.setattr(cutover, "inspect", lambda name, fmt: "0 false false" if "ExitCode" in fmt else "sha256:old")
    monkeypatch.setattr(cutover, "docker", lambda *a, **k: SimpleNamespace(stdout="", stderr=""))
    monkeypatch.setattr(cutover, "redis_buffers", lambda p: [])
    monkeypatch.setattr(cutover, "snapshot", lambda p, db=None: {"counts": {}, "spend": {}})
    monkeypatch.setattr(cutover, "time", SimpleNamespace(sleep=lambda s: None))
    refused = journal(tmp_path, phase="drained", gateway={"target_image_id": "sha256:new"})
    with pytest.raises(cutover.GateError, match="flush_native_shutdown_flush"):
        cutover.flush_core(p, refused, "flush", "since", 0)
    waived = journal(tmp_path, phase="drained", gateway={"target_image_id": "sha256:new"})
    cutover.flush_core(p, waived, "flush", "since", 0, waive_old_image=True)
    event = waived.latest("flush_native_shutdown_flush")
    assert event["waived"] and "proxy_batch_write_at 60 s" in event["detail"] and "10s plus up to 5s" not in event["detail"]


def test_preflight_refuses_a_session_that_is_not_in_the_gateway_schema():
    """B1's safety net: a wrong search_path used to read as a healthy empty database."""
    import inspect
    full = {"counts": {t: 1 for t in cutover.CORE_TABLES} | {"other": 0}, "spend": {}}
    ok, detail = cutover.database_gate(full, "litellm")
    assert ok and "4 tables" in detail
    for wrong in ({}, {"counts": {"some_other_app_table": 5}, "spend": {}},
                  {"counts": {"LiteLLM_SpendLogs": 1}, "spend": {}}):
        snapshot = wrong if "counts" in wrong else {"counts": {}, "spend": {}}
        ok, detail = cutover.database_gate(snapshot, "public")
        assert not ok, f"{snapshot} must not pass as the gateway schema"
        assert "public" in detail and "DB_SCHEMA" in detail
    # The gate must use it; a hard-coded True is what this replaces.
    assert "database_gate(" in inspect.getsource(cutover.cmd_preflight)
