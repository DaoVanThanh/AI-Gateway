"""Real PostgreSQL regressions for post-traffic rollback; isolated throwaway databases."""
import importlib.util
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_ROLLOUT_TEST") != "1", reason="Requires staging Postgres")
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("replay_cutover", ROOT / "ops/rollout/cutover.py")
cutover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cutover)


@pytest.fixture
def databases(monkeypatch):
    names = ["replay_" + uuid4().hex[:12] for _ in range(2)]

    def sql(p, query=None, *, db=None, stdin=None, **kwargs):
        result = subprocess.run(
            ["docker", "exec", "-i", "gateway-upgrade-stage-postgres-1", "psql", "-U", "staging",
             "-d", db or "postgres", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-f", "-"],
            input=query or stdin, capture_output=True, text=True, timeout=120)
        if result.returncode:
            raise cutover.GateError("SQL failed: " + result.stderr[-700:])
        return result.stdout

    monkeypatch.setattr(cutover, "psql", sql)
    monkeypatch.setattr(cutover, "REPLAY_ROWS", [])
    monkeypatch.setattr(cutover, "REPLAY_COUNTERS", [])
    monkeypatch.setattr(cutover, "REPLAY_DAILY", [])
    for name in names:
        sql(None, f'CREATE DATABASE "{name}";')
    try:
        yield SimpleNamespace(schema="public"), *names, sql
    finally:
        for name in names:
            sql(None, f'DROP DATABASE "{name}" WITH (FORCE);')


@pytest.mark.parametrize("table,owner", [
    ("LiteLLM_DailyUserSpend", "user_id"),
    ("LiteLLM_DailyTeamSpend", "team_id"),
    ("LiteLLM_DailyTagSpend", "tag"),
])
def test_old_stack_refuses_endpoint_collision_without_deleting_restored_rows(databases, monkeypatch, table, owner):
    p, live, old, sql = databases
    monkeypatch.setattr(cutover, "REPLAY_DAILY", [table])
    key = f'"{owner}", date, api_key, model, custom_llm_provider, mcp_namespaced_tool_name'
    shape = f'''id text PRIMARY KEY, "{owner}" text, date text, api_key text, model text,
        custom_llm_provider text, mcp_namespaced_tool_name text, spend double precision, prompt_tokens bigint'''
    sql(p, f'CREATE TABLE "{table}" ({shape}, endpoint text, UNIQUE ({key}, endpoint));', db=live)
    sql(p, f'CREATE TABLE "{table}" ({shape}, UNIQUE ({key}));', db=old)
    sql(p, f'''INSERT INTO "{table}" VALUES
        ('a','owner','2026-10-20','key','model','provider','tool',1,100,'/chat'),
        ('b','owner','2026-10-20','key','model','provider','tool',2,200,'/responses');''', db=live)
    sql(p, f'''INSERT INTO "{table}" VALUES
        ('backup','owner','2026-10-20','key','model','provider','tool',0.5,50);''', db=old)
    with pytest.raises(cutover.GateError):
        cutover.replay_delta(p, live, old, "2026-10-20T00:00:00Z")
    assert sql(p, f'SELECT id FROM "{table}";', db=old).strip() == "backup"
    assert sql(p, f'SELECT sum(spend) FROM "{table}";', db=live).strip() == "3"


@pytest.mark.parametrize("change", [
    "models = ARRAY['claude']", "expires = '2026-10-21'",
    "max_budget = 0.1", "rpm_limit = 1", "team_id = 'another-team'",
    """metadata = '{"guardrail_policy":"strict"}'""",
])
def test_old_stack_refuses_changed_existing_key_policy(databases, monkeypatch, change):
    p, live, old, sql = databases
    table = "LiteLLM_VerificationToken"
    monkeypatch.setattr(cutover, "REPLAY_COUNTERS", [(table, "token")])
    shape = '''token text PRIMARY KEY, spend double precision, model_spend jsonb, blocked boolean,
        models text[], expires timestamp, max_budget double precision, rpm_limit bigint, team_id text,
        metadata jsonb, created_at timestamp, updated_at timestamp'''
    for db in (live, old):
        sql(p, f'''CREATE TABLE "{table}" ({shape});
            INSERT INTO "{table}" VALUES ('key',0,'{{}}',false,ARRAY['claude','sonnet'],
                '2026-12-31',10,100,'team','{{}}','2026-10-01','2026-10-01');''', db=db)
    sql(p, f'UPDATE "{table}" SET {change}, spend = 0.5, updated_at = now();', db=live)
    with pytest.raises(cutover.GateError, match="policy|security|forward"):
        cutover.replay_delta(p, live, old, "2026-10-20T00:00:00Z")
    assert sql(p, f'SELECT spend FROM "{table}";', db=old).strip() == "0"


def test_old_stack_still_mirrors_spend_and_revocation(databases, monkeypatch):
    p, live, old, sql = databases
    table = "LiteLLM_VerificationToken"
    monkeypatch.setattr(cutover, "REPLAY_COUNTERS", [(table, "token")])
    for db in (live, old):
        sql(p, f'''CREATE TABLE "{table}" (token text PRIMARY KEY, spend double precision,
            model_spend jsonb, blocked boolean, models text[], updated_at timestamp);
            INSERT INTO "{table}" VALUES ('key',0,'{{}}',false,ARRAY['claude'],now()),
                ('revoked',0,'{{}}',false,ARRAY['claude'],now());''', db=db)
    sql(p, f'''UPDATE "{table}" SET spend=0.5, blocked=true, updated_at=now() WHERE token='key';
        DELETE FROM "{table}" WHERE token='revoked';''', db=live)
    _, problems = cutover.replay_delta(p, live, old, "2026-10-20T00:00:00Z")
    assert not problems
    assert sql(p, f'SELECT token, spend, blocked FROM "{table}";', db=old).strip() == "key|0.5|t"
