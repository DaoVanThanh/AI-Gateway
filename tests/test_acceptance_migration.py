"""Opt-in populated-schema migration and rollback acceptance (task 7, W3).

The foundation drill migrated an EMPTY baseline schema, so it proved nothing about populated
production data. This module loads the real 1.77.7 schema into THROWAWAY databases inside the
isolated staging Postgres, fills it with synthetic rows (including rows built to stress the new
unique keys), runs the official image's Prisma CLI to the 1.106.0 schema, and checks that every row
survives byte for byte, then restores the pre-migration backup with ops/backup/restore.sh.

Collision classes exercised (the new keys only ADD `endpoint`, or version/environment, to the old key):
  1. "distinct under the old key, equal under the new one": cannot exist. The new key is a superset of the old
     one, so the intact old unique index already forbids it; the fixture test proves the old index rejects it.
  2. NULL-bearing logical duplicates the old index allows (3 per daily table): preserved, new index ignores them.
  3. Drift (old unique index missing) with exact duplicates in Daily*Spend: preserved untouched, because every
     legacy row gets endpoint NULL and PostgreSQL unique indexes treat NULLs as distinct.
  4. Drift with a duplicate PromptTable.prompt_id: the only collision that blocks. The duplicate preflight sees it
     first; the migration then fails loudly (non-zero, P2002 / "could not create unique index"). No row is lost,
     but `prisma db push` is not atomic and leaves the schema half-migrated, whereas the same reviewed diff script
     applied with psql --single-transaction changes nothing. Restoring the pre-migration backup returns the exact
     pre-migration rows and shape (proved), so restore after any failed `db push`.
Guards on the guards (RED proofs): the row fingerprint is shown to catch seven kinds of silent loss, and a target
schema that drops a table is run through the real CLI to show the statement guard flags it and the rows really go.

Run STAGING_MIGRATION_TEST=1 with gateway-upgrade-stage up (Postgres, backup sidecar, gateway).
Nothing here connects to the staging `gateway` database's rows or to any production resource, makes
inference calls, or prints a credential: the connection URL comes from the stage gateway container's
own environment and reaches the CLI through the process environment, never the command line.
"""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import pytest

staged = pytest.mark.skipif(os.environ.get("STAGING_MIGRATION_TEST") != "1",
    reason="Requires the isolated staging Postgres/backup sidecar and the official image's Prisma CLI")

ROOT = Path(__file__).resolve().parents[1]
OLD_SCHEMA = Path(os.environ.get("OLD_SCHEMA_PRISMA", ROOT / ".venv" / "artifacts" / "schema-1.77.7.prisma"))
OLD_SCHEMA_SHA256 = "ae37c60331a4afbfedb08fbdaa104672836652a3affe37ff4200ff31037e252d"  # production image 68dbc987f436
PREFLIGHT_SQL = ROOT / "ops" / "migration" / "duplicate_preflight.sql"
IMAGE = "ghcr.nju.edu.cn/berriai/litellm@sha256:2e4c0371f3a8c28e4da131d77abaa8341cd3b0c2fcc4d34d7c5900431af7b9d0"
TARGET_SCHEMA = "/app/.venv/lib/python3.13/site-packages/litellm/proxy/schema.prisma"
TARGET_SCHEMA_SHA256 = "1ed6fbff070ed7cdf2fa86f667d7b6eedd6a0be2d7036250a54cfe360de183db"  # the 1.106.0 schema the image ships
PRISMA = "/app/.venv/bin/prisma"
NETWORK = "gateway-upgrade-stage_default"
POSTGRES = "gateway-upgrade-stage-postgres-1"
BACKUP = "gateway-upgrade-stage-backup-1"
STAGE_GATEWAY = "gateway-upgrade-stage-litellm-1"
SCHEMA = "litellm"  # production keeps the gateway tables in schema litellm of a dedicated database
RUN = uuid4().hex[:8]
DAILY = {"LiteLLM_DailyUserSpend": "user_id", "LiteLLM_DailyTeamSpend": "team_id", "LiteLLM_DailyTagSpend": "tag"}
DAILY_PREFIX = {"LiteLLM_DailyUserSpend": "dus", "LiteLLM_DailyTeamSpend": "dts", "LiteLLM_DailyTagSpend": "dtg"}
PREFLIGHT_TABLES = {*DAILY, "LiteLLM_PromptTable"}  # the tables ops/migration/duplicate_preflight.sql covers
# Indexes the 1.106.0 schema replaces: old unique keys without `endpoint`, old single-column owner
# indexes (now (owner, date)) and the old unique(prompt_id).
REPLACED_INDEXES = {
    "LiteLLM_DailyTagSpend_tag_date_api_key_model_custom_llm_pro_key", "LiteLLM_DailyTagSpend_tag_idx",
    "LiteLLM_DailyTeamSpend_team_id_date_api_key_model_custom_ll_key", "LiteLLM_DailyTeamSpend_team_id_idx",
    "LiteLLM_DailyUserSpend_user_id_date_api_key_model_custom_ll_key", "LiteLLM_DailyUserSpend_user_id_idx",
    "LiteLLM_PromptTable_prompt_id_key"}


def run(args, *, stdin=None, env=None, timeout=120, check=True):
    """Never put a secret in args: they appear in failure messages. Secrets travel in env."""
    result = subprocess.run(args, input=stdin.encode() if stdin is not None else None, capture_output=True, timeout=timeout, env=env)
    out, err = result.stdout.decode("utf-8", "replace"), result.stderr.decode("utf-8", "replace")
    if check:
        assert result.returncode == 0, f"{' '.join(args[:7])} -> exit {result.returncode}: {(err or out)[-1500:]}"
    return result.returncode, out, err


def psql(database, sql, *, check=True, single=False):
    """`single` runs the whole script in one transaction (all or nothing), like `psql --single-transaction`."""
    code, out, err = run(["docker", "exec", "-i", POSTGRES, "psql", "-U", "staging", "-d", database, "-X", "-q", "-A", "-t",
                          "-v", "ON_ERROR_STOP=1", *(["--single-transaction"] if single else []), "-f", "-"],
                         stdin=f"SET search_path TO {SCHEMA};\n" + sql, check=check)
    return (out.strip() if check else (code, out.strip(), err))


def database_url(database):
    """Derived from the stage gateway's own env; refuses anything that is not the stage Postgres."""
    assert database.startswith(f"migration_acc_{RUN}"), database
    env = json.loads(run(["docker", "inspect", STAGE_GATEWAY, "--format", "{{json .Config.Env}}"])[1])
    parts = urlsplit(next(e.split("=", 1)[1] for e in env if e.startswith("DATABASE_URL=")))
    assert parts.hostname == "postgres" and parts.port == 5432, "stage Postgres only"
    return urlunsplit(parts._replace(path="/" + database, query="schema=" + SCHEMA))


class Stage:
    def __init__(self):
        self.databases, self.tool, self.counter = [], f"gateway-upgrade-migration-tool-{RUN}", 0

    def start(self):
        """One official-image container for every Prisma call; the stage network is internal-only (no egress)."""
        run(["docker", "run", "-d", "--name", self.tool, "--network", NETWORK, "--entrypoint", "sleep", IMAGE, "3600"], timeout=300)
        run(["docker", "cp", str(OLD_SCHEMA), f"{self.tool}:/tmp/old.prisma"])
        # Name the toolchain the evidence came from, so a different CLI or target schema cannot pass silently.
        assert re.search(r"^prisma\s+:\s+5\.4\.2$", self.prisma_exec("--version")[1], re.M)
        assert run(["docker", "exec", self.tool, "sha256sum", TARGET_SCHEMA])[1].split()[0] == TARGET_SCHEMA_SHA256
        return self

    def prisma_exec(self, *args):
        return run(["docker", "exec", "-e", "CHECKPOINT_DISABLE=1", self.tool, PRISMA, *args], timeout=400)

    def database(self, template=None):
        self.counter += 1
        name = f"migration_acc_{RUN}_{self.counter}"
        run(["docker", "exec", POSTGRES, "psql", "-U", "staging", "-d", "postgres", "-X", "-v", "ON_ERROR_STOP=1", "-c",
             f'CREATE DATABASE "{name}"' + (f' TEMPLATE "{template}"' if template else "")])
        self.databases.append(name)
        return name

    def prisma(self, database, *args, check=True, timeout=400):
        env = {**os.environ, "DATABASE_URL": database_url(database), "CHECKPOINT_DISABLE": "1"}
        return run(["docker", "exec", "-e", "DATABASE_URL", "-e", "CHECKPOINT_DISABLE", self.tool, PRISMA, *args],
                   env=env, timeout=timeout, check=check)

    def migrate(self, database, *flags):
        return self.prisma(database, "db", "push", "--skip-generate", "--schema", TARGET_SCHEMA, *flags, check=False)

    def schema_diff(self, database, schema, *flags):
        """Introspect `database` and diff it against the datamodel in `schema` (exit 0 = identical with --exit-code)."""
        return self.prisma(database, "migrate", "diff", "--from-schema-datasource", schema,
                           "--to-schema-datamodel", schema, *flags, check=False)

    def close(self):
        try:
            run(["docker", "rm", "-f", self.tool], check=False)
            run(["docker", "exec", BACKUP, "rm", "-rf", f"/tmp/migration-acc-{RUN}"], check=False)
        finally:
            # Every DROP DATABASE waits for a Postgres checkpoint, which takes minutes when the shared host is busy.
            # Concurrent drops share checkpoints; sequential ones do not and overran a 120 s timeout, leaking databases.
            drop = lambda name: run(["docker", "exec", POSTGRES, "psql", "-U", "staging", "-d", "postgres", "-X", "-q", "-c",
                                     f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'], check=False, timeout=900)
            with ThreadPoolExecutor(max_workers=len(self.databases) or 1) as pool:
                list(pool.map(drop, self.databases))


def key_hash(n):
    return f"encode(sha256(convert_to('fixture-key-' || {n}, 'UTF8')), 'hex')"


def daily_sql(table, owner, prefix, owners):
    """24 rows: 18 complete-key rows; 2 that differ from each other only in the MCP tool; 3 logical duplicates
    that the old unique index allows only because a key column is NULL; 1 with BigInt values past 2^53."""
    cols = f"id, {owner}, date, api_key, model, custom_llm_provider, mcp_namespaced_tool_name, prompt_tokens, completion_tokens, spend, api_requests, successful_requests, failed_requests, updated_at"
    first = owners.split(",")[0]
    return f"""
INSERT INTO "{table}" ({cols})
SELECT '{prefix}-' || i, (ARRAY[{owners}])[1 + i % 3], to_char(date '2026-10-01' + i / 3, 'YYYY-MM-DD'), {key_hash("(1 + i % 6)")},
       (ARRAY['worker','claude','gemini'])[1 + i % 3], (ARRAY['openai','anthropic','gemini'])[1 + i % 3],
       CASE WHEN i % 2 = 0 THEN '' END, 1000 + i, 400 + i, round((i * 0.0137)::numeric, 6)::float8, 10 + i, 9 + i, 1, timestamp '2026-10-10 00:00:00'
FROM generate_series(0, 17) i;
INSERT INTO "{table}" ({cols}) VALUES
 ('{prefix}-tool-a', {first}, '2026-10-01', {key_hash(1)}, 'worker', 'openai', 'srv__search', 1, 1, 0.5, 1, 1, 0, timestamp '2026-10-10'),
 ('{prefix}-tool-b', {first}, '2026-10-01', {key_hash(1)}, 'worker', 'openai', 'srv__fetch', 2, 2, 0.25, 1, 1, 0, timestamp '2026-10-10'),
 ('{prefix}-nulldup-1', {first}, '2026-10-02', {key_hash(2)}, NULL, 'openai', NULL, 7, 7, 0.125, 1, 1, 0, timestamp '2026-10-10'),
 ('{prefix}-nulldup-2', {first}, '2026-10-02', {key_hash(2)}, NULL, 'openai', NULL, 7, 7, 0.125, 1, 1, 0, timestamp '2026-10-10'),
 ('{prefix}-nulldup-3', {first}, '2026-10-02', {key_hash(2)}, NULL, 'openai', NULL, 7, 7, 0.125, 1, 1, 0, timestamp '2026-10-10'),
 ('{prefix}-big', {first}, '2026-10-03', {key_hash(1)}, 'big', 'openai', '', 9007199254740993, 9223372036854775000, 1e-9, 9007199254740993, 1, 0, timestamp '2026-10-10');
"""


FIXTURES = """
INSERT INTO "LiteLLM_TeamTable" (team_id, team_alias, models, metadata, max_budget, spend, tpm_limit, rpm_limit, blocked) VALUES
 ('team-alpha', 'alpha-prod', '{worker,claude,gemini,auto}', '{"guardrail_policy":"strict","cache_mode":"exact"}', 100.5, 12.345678901234, 90000, 600, false),
 ('team-beta', 'beta-qa', '{worker,embed.default}', '{"guardrail_policy":"standard","cache_mode":"semantic"}', NULL, 0.000123456789, NULL, NULL, false),
 ('team-vn', 'nhóm-thử-nghiệm', '{worker}', '{"owner":"đội vận hành","tags":["a","b"]}', 5, 4.99, 1000, 10, true);
INSERT INTO "LiteLLM_UserTable" (user_id, user_alias, team_id, sso_user_id, user_email, teams, user_role, max_budget, spend, models, metadata) VALUES
 ('user-admin', 'admin', NULL, 'sso-1', 'admin@example.test', '{}', 'proxy_admin', NULL, 0, '{}', '{}'),
 ('user-a1', 'a1', 'team-alpha', 'sso-2', 'a1@example.test', '{team-alpha}', 'internal_user', 10, 1.5, '{worker}', '{"k":1}'),
 ('user-b1', 'b1', 'team-beta', NULL, NULL, '{team-beta}', 'internal_user', NULL, 0.25, '{}', '{}'),
 ('user-vn', 'Người dùng', 'team-vn', 'sso-3', 'vn@example.test', '{team-vn,team-alpha}', 'internal_user_viewer', 2, 0.01, '{worker}', '{}');
INSERT INTO "LiteLLM_VerificationToken" (token, key_alias, spend, expires, models, user_id, team_id, metadata, blocked, tpm_limit, rpm_limit, max_budget)
SELECT KEYHASH, 'fixture-key-' || i, i * 0.5, CASE WHEN i % 3 = 0 THEN timestamp '2027-01-01' END, ARRAY['worker'],
       (ARRAY['user-a1','user-b1','user-vn','user-admin','user-a1','user-b1'])[i], (ARRAY['team-alpha','team-beta','team-vn',NULL,'team-alpha','team-beta'])[i],
       jsonb_build_object('n', i), CASE WHEN i = 3 THEN true END, 1000 * i, 10 * i, CASE WHEN i < 4 THEN 25 END
FROM generate_series(1, 6) i;
INSERT INTO "LiteLLM_SpendLogs" (request_id, call_type, api_key, spend, total_tokens, prompt_tokens, completion_tokens, "startTime", "endTime",
       model, model_group, custom_llm_provider, "user", metadata, cache_hit, request_tags, team_id, status, messages, response)
SELECT 'req-' || lpad(i::text, 4, '0'), (ARRAY['acompletion','aembedding','aresponses'])[1 + i % 3], KEYHASH_I,
       round((i * 0.000137)::numeric, 9)::float8, 100 + i, 60 + i, 40, timestamp '2026-10-01' + i * interval '97 minutes',
       timestamp '2026-10-01 00:00:01.5' + i * interval '97 minutes', (ARRAY['worker','claude','gemini'])[1 + i % 3],
       (ARRAY['worker','claude','gemini'])[1 + i % 3], (ARRAY['openai','anthropic','gemini'])[1 + i % 3], 'user-a1',
       jsonb_build_object('user_api_key_team_id', 'team-alpha', 'spend_logs_metadata', jsonb_build_object('gateway_call_kind', 'generation', 'n', i)),
       CASE WHEN i % 7 = 0 THEN 'True' ELSE 'False' END, ('["fixture","tag-' || i % 4 || '"]')::jsonb, 'team-alpha',
       CASE WHEN i % 11 = 0 THEN 'failure' ELSE 'success' END, '{}'::jsonb, '{}'::jsonb
FROM generate_series(1, 60) i;
INSERT INTO "LiteLLM_PromptTable" (id, prompt_id, litellm_params, prompt_info, updated_at) VALUES
 ('prompt-1', 'greeting', '{"model":"worker","prompt":"Xin chào {{name}}"}', '{"v":1}', timestamp '2026-10-10'),
 ('prompt-2', 'Greeting', '{"model":"claude"}', NULL, timestamp '2026-10-10'),
 ('prompt-3', 'greeting ', '{"model":"gemini"}', '{}', timestamp '2026-10-10'),
 ('prompt-4', 'tóm-tắt', '{"model":"worker","tools":[]}', '{"owner":"team-vn"}', timestamp '2026-10-10');
""".replace("KEYHASH_I", key_hash("(1 + i % 6)")).replace("KEYHASH", key_hash("i"))
FIXTURES += daily_sql("LiteLLM_DailyUserSpend", "user_id", "dus", "'user-a1','user-b1','user-vn'")
FIXTURES += daily_sql("LiteLLM_DailyTeamSpend", "team_id", "dts", "'team-alpha','team-beta','team-vn'")
FIXTURES += daily_sql("LiteLLM_DailyTagSpend", "tag", "dtg", "'env:prod','env:qa','team:alpha'")
FIXTURE_ROWS = {"LiteLLM_TeamTable": 3, "LiteLLM_UserTable": 4, "LiteLLM_VerificationToken": 6, "LiteLLM_SpendLogs": 60,
                "LiteLLM_DailyUserSpend": 24, "LiteLLM_DailyTeamSpend": 24, "LiteLLM_DailyTagSpend": 24, "LiteLLM_PromptTable": 4}


def columns_of(database):
    rows = psql(database, f"""SELECT table_name, string_agg('"' || column_name || '"', ',' ORDER BY ordinal_position)
        FROM information_schema.columns WHERE table_schema = '{SCHEMA}' GROUP BY table_name ORDER BY table_name;""")
    return dict(line.split("|", 1) for line in rows.splitlines())


def fingerprint(database, columns, mutation=None):
    """Row count plus an order-independent hash of every row restricted to `columns` (the OLD column list).
    `mutation` (SQL) is applied inside a transaction that is rolled back once the hash is taken."""
    selects = [f"""SELECT '{table}', count(*), coalesce(md5(string_agg(h, '' ORDER BY h)), '')
        FROM (SELECT md5(ROW({cols})::text) AS h FROM "{table}") s""" for table, cols in columns.items()]
    sql = "\nUNION ALL\n".join(selects) + ";"
    result = {}
    for line in psql(database, f"BEGIN;\n{mutation};\n{sql}\nROLLBACK;" if mutation else sql).splitlines():
        table, count, digest = line.split("|")
        result[table] = (int(count), digest)
    return result


def preflight(database):
    code, out, err = run(["docker", "exec", "-i", "-e", f"PGOPTIONS=-c search_path={SCHEMA}", POSTGRES, "psql", "-U", "staging", "-d", database,
                          "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-f", "-"], stdin=PREFLIGHT_SQL.read_text(encoding="utf-8"))
    return sorted(line for line in out.splitlines() if line)


def unsafe_statements(sql, old_columns):
    """Statements in a Prisma diff script that could lose or reject populated data. Empty list = purely additive
    apart from the known replaced indexes. Anything the guard does not recognise is flagged (fail closed)."""
    findings = []
    for raw in re.sub(r"--[^\n]*", "", sql).split(";"):
        statement = " ".join(raw.split())
        unique = re.match(r'CREATE UNIQUE INDEX "[^"]+" ON "([^"]+)"', statement)
        if unique:
            # A unique index can fail on populated data. Only the tables the duplicate preflight checks, and
            # brand-new (empty) tables, are acceptable.
            if unique.group(1) in old_columns and unique.group(1) not in PREFLIGHT_TABLES:
                findings.append(statement)
            continue
        if not statement or re.match(r"CREATE INDEX |CREATE TABLE ", statement):
            continue
        drop = re.fullmatch(r'DROP INDEX "([^"]+)"', statement)
        if drop:
            if drop.group(1) not in REPLACED_INDEXES:
                findings.append(statement)
            continue
        alter = re.match(r'ALTER TABLE "([^"]+)" (.*)', statement)
        if not alter:
            findings.append(statement)
            continue
        for clause in re.split(r",\s*(?=ADD |DROP |ALTER )", alter.group(2)):
            column = re.match(r'ADD COLUMN "[^"]+" (.*)', clause)
            foreign = re.match(r'ADD CONSTRAINT "[^"]+" FOREIGN KEY \("([^"]+)"\)', clause)
            if column and not ("NOT NULL" in column.group(1) and "DEFAULT" not in column.group(1)):
                continue  # a NOT NULL column without DEFAULT would fail on any populated table
            if foreign and f'"{foreign.group(1)}"' not in old_columns.get(alter.group(1), "").split(","):
                continue  # a foreign key over an existing column could reject orphan rows
            findings.append(statement)
            break
    return findings


def shape(database):
    """One hash over every column definition and index definition in the gateway schema."""
    return psql(database, f"""SELECT md5(string_agg(x, E'\\n' ORDER BY x)) FROM (
        SELECT 'c:' || table_name || '.' || column_name || ':' || data_type || ':' || is_nullable || ':' || coalesce(column_default, '') AS x
          FROM information_schema.columns WHERE table_schema = '{SCHEMA}'
        UNION ALL SELECT 'i:' || indexdef FROM pg_indexes WHERE schemaname = '{SCHEMA}') s;""")


def backup(database):
    """The repo's real ops/backup/backup.sh, into a private directory so the sidecar's own rotation is untouched."""
    folder = f"/tmp/migration-acc-{RUN}"
    run(["docker", "exec", "-e", f"PGDATABASE={database}", "-e", f"PGSCHEMA={SCHEMA}", "-e", f"BACKUP_DIR={folder}", BACKUP, "bash", "/ops/backup.sh", "once"])
    files = run(["docker", "exec", BACKUP, "bash", "-c", f"ls {folder}/{database}_{SCHEMA}_*.dump"])[1].split()
    assert len(files) == 1, files
    return files[0]


def restore(source, target, dump):
    """The repo's real ops/backup/restore.sh into an existing EMPTY database."""
    return run(["docker", "exec", "-e", f"PGDATABASE={source}", "-e", f"PGTARGETDATABASE={target}", "-e", f"PGSCHEMA={SCHEMA}",
                BACKUP, "bash", "/ops/restore.sh", dump], check=False)


def drifted(stage, old, *, prompt=False, daily=False):
    """A clone of the populated old database whose old unique indexes were dropped (schema drift, the only way
    exact duplicates can exist) and into which logical duplicates were then inserted."""
    database, sql = stage.database(old.db), []
    if prompt:
        sql += ['DROP INDEX "LiteLLM_PromptTable_prompt_id_key";',
                """INSERT INTO "LiteLLM_PromptTable" (id, prompt_id, litellm_params, updated_at) VALUES ('prompt-dup', 'greeting', '{"model":"dup"}', timestamp '2026-10-11');"""]
    if daily:
        for table, owner in DAILY.items():
            index = next(i for i in REPLACED_INDEXES if i.startswith(table) and i.endswith("_key"))
            cols = f"{owner}, date, api_key, model, custom_llm_provider, mcp_namespaced_tool_name, prompt_tokens, completion_tokens, spend, api_requests, successful_requests, failed_requests, updated_at"
            sql += [f'DROP INDEX "{index}";', f"""INSERT INTO "{table}" (id, {cols}) SELECT 'dup-' || g, {cols}
                FROM "{table}", generate_series(1, 2) g WHERE id = '{DAILY_PREFIX[table]}-2';"""]
    psql(database, "\n".join(sql))
    return database


def duplicate_daily_row(table, new_id, endpoint=None):
    """Copy of the complete-key row `<prefix>-2`; `endpoint` is an SQL literal (omit it for the old schema)."""
    key = f"{DAILY[table]}, date, api_key, model, custom_llm_provider, mcp_namespaced_tool_name"
    column, value = ("", "") if endpoint is None else (", endpoint", f", {endpoint}")
    return f"""INSERT INTO "{table}" (id, {key}{column}, updated_at) SELECT '{new_id}', {key}{value}, now()
        FROM "{table}" WHERE id = '{DAILY_PREFIX[table]}-2';"""


@pytest.fixture(scope="module")
def stage():
    assert OLD_SCHEMA.is_file(), f"1.77.7 schema artifact missing: {OLD_SCHEMA} (set OLD_SCHEMA_PRISMA)"
    assert hashlib.sha256(OLD_SCHEMA.read_bytes()).hexdigest() == OLD_SCHEMA_SHA256, "not the schema the production image ships"
    harness = Stage()
    try:
        yield harness.start()
    finally:
        harness.close()


@pytest.fixture(scope="module")
def old(stage):
    """Populated database in the exact 1.77.7 shape; only ever used as a template, never migrated itself."""
    database = stage.database()
    code, out, err = stage.prisma(database, "db", "push", "--skip-generate", "--schema", "/tmp/old.prisma", check=False)
    assert code == 0, (out + err)[-800:]
    psql(database, FIXTURES)
    columns = columns_of(database)
    return SimpleNamespace(db=database, columns=columns, before=fingerprint(database, columns), shape=shape(database))


@pytest.fixture(scope="module")
def diff_sql(stage, old):
    code, out, err = stage.schema_diff(old.db, TARGET_SCHEMA, "--script")
    assert code == 0 and "CREATE TABLE" in out, (out + err)[-800:]
    return out


@pytest.fixture(scope="module")
def migrated(stage, old, diff_sql):
    """The operator sequence on a populated clone: preflight, guard, backup, then migrate."""
    database = stage.database(old.db)
    assert preflight(database) == [] and unsafe_statements(diff_sql, old.columns) == []
    dump = backup(database)
    code, out, err = stage.migrate(database, "--accept-data-loss")
    return SimpleNamespace(db=database, dump=dump, code=code, output=out + err)


@pytest.fixture(scope="module")
def drift_both(stage, old):
    """Shared by the read-only checks: every database costs a checkpoint to drop at teardown."""
    return drifted(stage, old, prompt=True, daily=True)


def test_guard_flags_statements_that_could_lose_or_reject_populated_rows():
    old_columns = {"LiteLLM_Old": '"a","b"', "LiteLLM_Other": '"id"'}
    additive = """-- DropIndex
DROP INDEX "LiteLLM_PromptTable_prompt_id_key";
-- AlterTable
ALTER TABLE "LiteLLM_Old" ADD COLUMN "x" TEXT,
ADD COLUMN "y" BIGINT NOT NULL DEFAULT 0;
CREATE TABLE "LiteLLM_New" ("id" TEXT NOT NULL, "old_a" TEXT);
CREATE UNIQUE INDEX "n" ON "LiteLLM_New"("id");
CREATE UNIQUE INDEX "p" ON "LiteLLM_PromptTable"("prompt_id", "version", "environment");
ALTER TABLE "LiteLLM_New" ADD CONSTRAINT "n_fk" FOREIGN KEY ("old_a") REFERENCES "LiteLLM_Old"("a") ON DELETE SET NULL;"""
    assert unsafe_statements(additive, {**old_columns, "LiteLLM_PromptTable": '"prompt_id"'}) == []
    for bad in ['DROP TABLE "LiteLLM_Old";', 'ALTER TABLE "LiteLLM_Old" DROP COLUMN "a";', 'TRUNCATE "LiteLLM_Old";', 'DELETE FROM "LiteLLM_Old";',
                'ALTER TABLE "LiteLLM_Old" ALTER COLUMN "a" TYPE INTEGER;', 'ALTER TABLE "LiteLLM_Old" RENAME COLUMN "a" TO "z";',
                'ALTER TABLE "LiteLLM_Old" ADD COLUMN "ok" TEXT, DROP COLUMN "a";',
                'ALTER TABLE "LiteLLM_Old" ADD COLUMN "z" TEXT NOT NULL;',  # fails on any populated table
                'DROP INDEX "some_unreviewed_index";',
                'CREATE UNIQUE INDEX "u" ON "LiteLLM_Other"("id");',  # unique key on an existing table the preflight does not cover
                'ALTER TABLE "LiteLLM_Old" ADD CONSTRAINT "f" FOREIGN KEY ("a") REFERENCES "LiteLLM_Other"("id");',  # may reject orphans
                'UPDATE "LiteLLM_Old" SET "a" = NULL;']:
        assert unsafe_statements(bad, old_columns), bad


@staged
def test_fixture_is_a_populated_1_77_7_database_and_old_keys_forbid_exact_duplicates(stage, old):
    assert len(old.columns) == 29 and "endpoint" not in old.columns["LiteLLM_DailyUserSpend"]
    assert {table: old.before[table][0] for table in FIXTURE_ROWS} == FIXTURE_ROWS
    scratch = stage.database(old.db)
    assert preflight(scratch) == []
    for table in DAILY:
        # Under the intact old unique index an exact duplicate of a complete-key row cannot be inserted, so no
        # row can be "distinct under the old key yet equal under the new superset key".
        code, out, err = psql(scratch, duplicate_daily_row(table, "x"), check=False)
        assert code != 0 and "violates unique constraint" in err, (table, err)
    code, out, err = psql(scratch, """INSERT INTO "LiteLLM_PromptTable" (id, prompt_id, litellm_params, updated_at) VALUES ('x', 'greeting', '{}', now());""", check=False)
    assert code != 0 and "LiteLLM_PromptTable_prompt_id_key" in err
    # NULL-bearing logical duplicates ARE legal under the old index; they are in the fixture and must survive.
    assert psql(old.db, """SELECT count(*) FROM "LiteLLM_DailyUserSpend" WHERE id LIKE 'dus-nulldup-%'""") == "3"


@staged
def test_target_diff_is_additive_so_migration_has_no_statement_that_can_drop_rows(old, diff_sql):
    assert unsafe_statements(diff_sql, old.columns) == []
    dropped = set(re.findall(r'^DROP INDEX "([^"]+)"', diff_sql, re.M))
    assert dropped == REPLACED_INDEXES
    for index in ("LiteLLM_DailyUserSpend", "LiteLLM_DailyTeamSpend", "LiteLLM_DailyTagSpend"):
        assert re.search(rf'CREATE UNIQUE INDEX "[^"]+" ON "{index}"\([^)]*"mcp_namespaced_tool_name", "endpoint"\)', diff_sql)
    assert 'ON "LiteLLM_PromptTable"("prompt_id", "version", "environment")' in diff_sql


@staged
def test_a_destructive_target_schema_is_caught_by_the_guard_and_by_the_row_comparison(stage, old, tmp_path):
    """RED proof against the REAL toolchain: a target schema lacking a table makes `db push --accept-data-loss` drop
    its rows. The statement guard flags the script beforehand and the comparison cannot pass afterwards."""
    text = OLD_SCHEMA.read_text(encoding="utf-8")
    broken = re.sub(r"model LiteLLM_PromptTable \{.*?\n\}\n", "", text, flags=re.S)
    assert broken != text
    (tmp_path / "lossy.prisma").write_text(broken, encoding="utf-8")
    run(["docker", "cp", str(tmp_path / "lossy.prisma"), f"{stage.tool}:/tmp/lossy.prisma"])
    database = stage.database(old.db)
    code, script, err = stage.schema_diff(database, "/tmp/lossy.prisma", "--script")
    assert code == 0 and 'DROP TABLE "LiteLLM_PromptTable"' in script, (script + err)[-400:]
    assert unsafe_statements(script, old.columns) == ['DROP TABLE "LiteLLM_PromptTable"']
    code, out, err = stage.prisma(database, "db", "push", "--skip-generate", "--schema", "/tmp/lossy.prisma", "--accept-data-loss", check=False)
    assert code == 0, (out + err)[-400:]  # the tool happily loses the rows when told to: the net above is what stops it
    assert "LiteLLM_PromptTable" not in columns_of(database)
    code, out, err = psql(database, 'SELECT count(*) FROM "LiteLLM_PromptTable"', check=False)
    assert code != 0 and "does not exist" in err


def load_cutover():
    path = ROOT / "ops" / "rollout" / "cutover.py"
    if not path.is_file():
        pytest.skip("ops/rollout/cutover.py is not present")
    spec = importlib.util.spec_from_file_location("cutover_under_acceptance", path)
    cutover = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cutover)
    return cutover


@staged
def test_rollout_cutover_script_gate_accepts_the_real_target_diff(diff_sql):
    """The cutover tool's own migrate_script_safe gate must pass the real 1.77.7 -> 1.106.0 script, or the
    gated cutover can never proceed without a waiver."""
    total, blocked = load_cutover().classify_migration(diff_sql)
    assert total > 200 and blocked == [], f"{len(blocked)} of {total} statements blocked, first: {blocked[:2]}"


@staged
def test_rollout_cutover_duplicate_gate_agrees_with_the_preflight_on_populated_data(old, drift_both):
    """cutover.py's migrate_unique_preflight is the gate that actually blocks a cutover. On populated data it must stay
    silent for the NULL-bearing duplicates the old index legally allows (no false block) and count real duplicates."""
    cutover = load_cutover()
    keys = {table: [owner, "date", "api_key", "model", "custom_llm_provider", "mcp_namespaced_tool_name"] for table, owner in DAILY.items()}
    keys["LiteLLM_PromptTable"] = ["prompt_id"]  # the live columns that exist of the new key (version, environment do not yet)
    count = lambda database: {table: psql(database, cutover.duplicate_sql(SCHEMA, table, columns)) for table, columns in keys.items()}
    assert psql(old.db, """SELECT count(*) FROM "LiteLLM_DailyUserSpend" WHERE id LIKE 'dus-nulldup-%'""") == "3"
    assert count(old.db) == dict.fromkeys(keys, "0")
    assert count(drift_both) == dict.fromkeys(keys, "1")


@staged
def test_row_fingerprint_detects_every_kind_of_silent_loss(stage, old):
    """RED proof for the preservation assertions below: each defect a lossy migration could introduce changes the fingerprint."""
    lossy = {
        "deleted row": """DELETE FROM "LiteLLM_PromptTable" WHERE id = 'prompt-3'""",
        "deduplicated NULL-bearing duplicate": """DELETE FROM "LiteLLM_DailyUserSpend" WHERE id = 'dus-nulldup-3'""",
        "rounded float": """UPDATE "LiteLLM_TeamTable" SET spend = round(spend::numeric, 2) WHERE team_id = 'team-alpha'""",
        "BigInt narrowed past 2^53": """UPDATE "LiteLLM_DailyTeamSpend" SET prompt_tokens = 9007199254740992 WHERE id = 'dts-big'""",
        "NULL normalised to empty string": """UPDATE "LiteLLM_DailyTagSpend" SET mcp_namespaced_tool_name = '' WHERE mcp_namespaced_tool_name IS NULL""",
        "JSON rewritten": """UPDATE "LiteLLM_PromptTable" SET litellm_params = '{}' WHERE id = 'prompt-4'""",
        "spend log truncated": """DELETE FROM "LiteLLM_SpendLogs" WHERE request_id = 'req-0060'""",
    }
    scratch = stage.database(old.db)
    assert fingerprint(scratch, old.columns) == old.before, "an untouched clone must match, or this proves nothing"
    for defect, sql in lossy.items():
        assert fingerprint(scratch, old.columns, mutation=sql) != old.before, f"fingerprint missed: {defect}"
    assert fingerprint(scratch, old.columns) == old.before  # every mutation was rolled back


@staged
def test_duplicate_preflight_detects_collisions_before_anything_is_migrated(old, drift_both):
    assert preflight(drift_both) == [
        "LiteLLM_DailyTagSpend|legacy_duplicate_kept|1|3", "LiteLLM_DailyTeamSpend|legacy_duplicate_kept|1|3",
        "LiteLLM_DailyUserSpend|legacy_duplicate_kept|1|3", "LiteLLM_PromptTable|blocking|1|2"]
    assert shape(drift_both) != old.shape  # drift fixture really lacks the old unique indexes; nothing was migrated


@staged
def test_unflagged_prisma_push_refuses_a_populated_database_and_changes_nothing(stage, old):
    database = stage.database(old.db)
    code, out, err = stage.migrate(database)
    assert code != 0 and "--accept-data-loss" in out + err
    assert "`LiteLLM_PromptTable` will be added" in out and "`LiteLLM_DailyUserSpend` will be added" in out
    assert fingerprint(database, old.columns) == old.before and shape(database) == old.shape


@staged
def test_populated_migration_keeps_every_row_and_applies_the_new_keys(stage, old, migrated):
    assert migrated.code == 0, migrated.output[-800:]
    after = fingerprint(migrated.db, old.columns)
    assert after == old.before  # all 29 tables: counts and every old column of every row
    assert {table: after[table][0] for table in FIXTURE_ROWS} == FIXTURE_ROWS
    assert psql(migrated.db, """SELECT prompt_tokens || '/' || completion_tokens FROM "LiteLLM_DailyUserSpend" WHERE id = 'dus-big'""") == "9007199254740993/9223372036854775000"
    code, out, err = stage.schema_diff(migrated.db, TARGET_SCHEMA, "--script", "--exit-code")
    assert code == 0 and "empty migration" in out, (out + err)[-500:]  # the migrated database IS the 1.106.0 schema
    assert psql(migrated.db, 'SELECT count(*) FROM "LiteLLM_DailyUserSpend" WHERE endpoint IS NOT NULL') == "0"
    assert psql(migrated.db, '''SELECT string_agg(DISTINCT version || '/' || environment, ',') FROM "LiteLLM_PromptTable"''') == "1/development"
    for table in DAILY:
        # New key: a repeated NON-NULL endpoint is rejected, a different endpoint or NULL endpoints are not.
        assert psql(migrated.db, "BEGIN; " + duplicate_daily_row(table, "n1", "'/v1/chat/completions'") + duplicate_daily_row(table, "n2", "'/v1/embeddings'")
                    + duplicate_daily_row(table, "n3", "NULL") + duplicate_daily_row(table, "n4", "NULL") + "ROLLBACK;") == ""
        code, out, err = psql(migrated.db, "BEGIN; " + duplicate_daily_row(table, "n1", "'/v1/chat/completions'") + duplicate_daily_row(table, "n2", "'/v1/chat/completions'"), check=False)
        assert code != 0 and "violates unique constraint" in err, table
    insert = """INSERT INTO "LiteLLM_PromptTable" (id, prompt_id, version, environment, litellm_params, updated_at) VALUES ('{}', 'greeting', {}, '{}', '{{}}', now());"""
    assert psql(migrated.db, "BEGIN; " + insert.format("v2", 2, "development") + insert.format("prod", 1, "production") + "ROLLBACK;") == ""
    code, out, err = psql(migrated.db, "BEGIN; " + insert.format("dup", 1, "development"), check=False)
    assert code != 0 and "LiteLLM_PromptTable_prompt_id_version_environment_key" in err


@staged
def test_rollback_restores_the_pre_migration_backup_but_would_lose_post_traffic_rows(stage, old, migrated):
    live = stage.database(migrated.db)  # the migrated database after it took traffic; `migrated` itself stays pristine
    psql(live, """INSERT INTO "LiteLLM_SpendLogs" (request_id, call_type, "startTime", "endTime") VALUES ('post-traffic', 'acompletion', now(), now());""")
    target = stage.database()
    assert shape(migrated.db) != old.shape and shape(live) != old.shape  # the old-shape comparison below can fail
    code, out, err = restore(live, target, migrated.dump)
    assert code == 0 and '"outcome":"success"' in out, err[-500:]
    assert fingerprint(target, old.columns) == old.before and shape(target) == old.shape
    code, out, err = stage.schema_diff(target, "/tmp/old.prisma", "--script", "--exit-code")
    assert code == 0 and "empty migration" in out, (out + err)[-500:]  # restored database IS the 1.77.7 schema again
    assert psql(target, "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'litellm' AND column_name = 'endpoint'") == "0"
    # Restoring after traffic is lossy by construction: this is why post-traffic rollback must never be a blind restore.
    assert psql(live, """SELECT count(*) FROM "LiteLLM_SpendLogs" WHERE request_id = 'post-traffic'""") == "1"
    assert psql(target, """SELECT count(*) FROM "LiteLLM_SpendLogs" WHERE request_id = 'post-traffic'""") == "0"


@staged
def test_duplicate_prompt_makes_db_push_fail_loudly_but_leaves_the_schema_half_migrated(stage, old):
    """No row is lost, yet `prisma db push` is NOT atomic: DDL ahead of the failing CREATE UNIQUE INDEX stays applied.
    The only rollback after a failed push is therefore the pre-migration backup, never retrying on top of it."""
    database = drifted(stage, old, prompt=True)
    before, structure = fingerprint(database, old.columns), shape(database)
    assert "LiteLLM_PromptTable|blocking|1|2" in preflight(database)
    dump = backup(database)  # the operator's pre-migration backup
    code, out, err = stage.migrate(database, "--accept-data-loss")
    # Prisma reports the failed CREATE UNIQUE INDEX as P2002 naming the new key; exit status is non-zero.
    assert code != 0 and "P2002" in out + err and "`prompt_id`,`version`,`environment`" in out + err, (out + err)[-600:]
    assert fingerprint(database, old.columns) == before  # rows intact
    assert shape(database) != structure and "endpoint" in columns_of(database)["LiteLLM_DailyUserSpend"]  # partially migrated
    assert psql(database, "SELECT count(*) FROM pg_indexes WHERE indexname = 'LiteLLM_PromptTable_prompt_id_version_environment_key'") == "0"
    # The recovery path: restoring the pre-migration backup returns the exact pre-migration rows and shape.
    target = stage.database()
    code, out, err = restore(database, target, dump)
    assert code == 0 and '"outcome":"success"' in out, err[-500:]
    assert fingerprint(target, old.columns) == before and shape(target) == structure


@staged
def test_reviewed_diff_script_in_one_transaction_yields_the_same_database_as_db_push(stage, old, diff_sql, migrated):
    """The path the rollout tool takes: apply the reviewed `prisma migrate diff --script` with psql --single-transaction."""
    database = stage.database(old.db)
    psql(database, diff_sql, single=True)
    assert fingerprint(database, old.columns) == old.before
    assert shape(database) == shape(migrated.db)


@staged
def test_reviewed_diff_script_is_all_or_nothing_when_a_unique_index_cannot_be_built(stage, old):
    database = drifted(stage, old, prompt=True)
    before, structure = fingerprint(database, old.columns), shape(database)
    code, diff, error = stage.schema_diff(database, TARGET_SCHEMA, "--script")  # a script is generated from the LIVE database
    assert code == 0 and "CREATE UNIQUE INDEX" in diff, error[-400:]
    code, out, err = psql(database, diff, check=False, single=True)
    assert code != 0 and "could not create unique index" in err and "LiteLLM_PromptTable_prompt_id_version_environment_key" in err, err[-600:]
    assert fingerprint(database, old.columns) == before and shape(database) == structure


@staged
def test_legacy_daily_duplicates_are_kept_untouched_because_endpoint_is_null(stage, old):
    database = drifted(stage, old, daily=True)
    before = fingerprint(database, old.columns)
    assert not any("blocking" in line for line in preflight(database))
    code, out, err = stage.migrate(database, "--accept-data-loss")
    assert code == 0, (out + err)[-800:]
    assert fingerprint(database, old.columns) == before
    for table in DAILY:
        assert psql(database, f'''SELECT count(*) || '/' || count(endpoint) FROM "{table}"''') == "26/0"
