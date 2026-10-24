#!/usr/bin/env python3
"""Gated cutover tooling for the LiteLLM gateway upgrade. Stdlib only.

    preflight -> drain -> flush -> backup -> migrate -> validate -> reopen

Every step refuses to run out of order and records its gates in a journal
(ops/rollout/state/<run>/journal.json). Rollback reads that journal, so the
pre-traffic and post-traffic paths are chosen by recorded facts, not by memory:
a blind database restore after traffic reopened is not reachable from here.

The default target is the isolated staging stack. Production needs both
--target prod and --allow-production. Runbook: docs/cutover.md
"""
import argparse
import atexit
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from gateway_operations import VERIFIED_DIGEST, validate_image  # noqa: E402  (constants only, no litellm import)

# Generated Prisma client and both schema copies of the official image carry this hash.
TARGET_SCHEMA_SHA256 = "1ed6fbff070ed7cdf2fa86f667d7b6eedd6a0be2d7036250a54cfe360de183db"
PG_IMAGE = "postgres:17-bookworm"
NEUTRAL = "cutover-validation-no-credential"
NEUTRAL_ENV = ["OPENROUTER_API_KEY", "NVIDIA_NIM_API_KEY", "NVIDIA_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
               "ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "LANGSMITH_API_KEY"]
VALIDATION_PREFIX = "cutover-validation-"
PRODUCTION_NAMES = {"llm-gateway", "llm-caddy", "pgvector", "redis", "presidio-analyzer", "presidio-anonymizer",
                    "llm-otel-collector", "llm-tempo", "llm-prometheus", "llm-grafana", "llm-loki", "llm-alloy",
                    "llm-alertmanager", "llm-postgres-exporter", "llm-redis-exporter"}
MUTATING = {"stop", "kill", "start", "restart", "rm", "rename", "exec", "pause", "unpause", "update", "cp", "create", "commit"}
RAG_CONSUMERS = ["rag-ai-orchestrator-api-1", "rag-knowledge-search-api-1"]  # reach :4000 directly, bypassing Caddy
STAGE_PROJECT = re.compile(r"gateway-(upgrade-stage|rollout-drill)[a-z0-9-]*")
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KEY_HASH = re.compile(r"^[0-9a-f]{64}$")
STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+$")
FLUSH_ERRORS = re.compile(r"Error flushing|graceful_shutdown_timeout|ClientNotConnected", re.I)
SECRETS = set()
ALLOW_PRODUCTION = False

REQUIRED_GATES = [
    "drain_raw_closed", "drain_consumers_untouched", "flush_graceful_exit", "flush_no_errors",
    "flush_redis_buffers_empty", "flush_ledger_quiescent", "backup_exported", "backup_restore_verified",
    "migrate_target_image", "migrate_target_schema", "migrate_script_safe", "migrate_unique_preflight",
    "migrate_in_sync", "migrate_rows_preserved", "validate_neutral_credentials", "validate_unpublished",
    "validate_liveness", "validate_readiness", "validate_database", "validate_auth", "validate_models",
    "validate_no_provider_probes", "validate_guardrail", "validate_boundary", "validate_smoke_embedding", "validate_still_drained", "validate_ledger_clean",
]
EDGE_GATES = ["drain_edge_closed"]


class GateError(Exception):
    pass


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def redact(text):
    text = re.sub(r"((?:postgres(?:ql)?|rediss?)://)[^@\s/]*@", r"\1<redacted>@", text or "")
    text = re.sub(r"sk-[A-Za-z0-9_\-]{8,}", "sk-<redacted>", text)
    for secret in SECRETS:
        if secret:
            text = text.replace(secret, "<redacted>")
    return text


def ident(value):
    if not IDENT.fullmatch(value):
        raise GateError(f"unsafe SQL identifier {value!r}")
    return value


# ---------------------------------------------------------------- guards ----

def guard(argv):
    """Last line of defence below every subprocess: production and rag-* stay untouched."""
    if len(argv) > 1 and argv[0] == "docker" and argv[1] in MUTATING:
        for arg in argv[2:]:
            if arg.startswith("rag-"):
                raise GateError(f"refusing to {argv[1]} {arg}: rag-* services are never touched by this tool")
            if arg in PRODUCTION_NAMES and not ALLOW_PRODUCTION:
                raise GateError(f"refusing to {argv[1]} production container {arg} without --allow-production")
    if "-p" in argv and argv[argv.index("-p") + 1] == "llm-gateway" and not ALLOW_PRODUCTION:
        raise GateError("compose project llm-gateway is production; pass --target prod --allow-production")


def run(argv, *, input=None, env=None, timeout=300, check=True):
    """Bytes in and out: text mode would turn every \n of a COPY or SQL stream into \r\n on Windows."""
    guard(argv)
    raw = subprocess.run(argv, input=None if input is None else input.encode("utf-8"), capture_output=True,
                         env={**os.environ, **(env or {})}, timeout=timeout)
    result = subprocess.CompletedProcess(argv, raw.returncode, raw.stdout.decode("utf-8", "replace"), raw.stderr.decode("utf-8", "replace"))
    if check and result.returncode:
        raise GateError(f"{' '.join(argv[:3])} exited {result.returncode}: {redact(result.stderr.strip() or result.stdout.strip())[-500:]}")
    return result


def docker(*args, **kw):
    return run(["docker", *args], **kw)


def inspect(name, fmt):
    result = docker("inspect", "--format", fmt, name, check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def running(name):
    return bool(name) and inspect(name, "{{.State.Running}}") == "true"


def tcp_open(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=3).close()
        return True
    except OSError:
        return False


def http(method, url, *, key=None, body=None, timeout=20):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(url, method=method, headers=headers,
                                     data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError):
        return None, ""


def wait_ready(base, timeout=300):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if http("GET", base + "/health/liveliness", timeout=5)[0] == 200 and http("GET", base + "/health/readiness", timeout=5)[0] == 200:
            return True
        time.sleep(3)
    return False


# --------------------------------------------------------------- profile ----

@dataclass
class Profile:
    target: str
    project: str
    compose_files: list
    env_file: Path
    gateway: str
    edge: str
    edge_port: int
    port: int
    schema: str
    consumers: list
    config_file: Path
    extra_env: dict = field(default_factory=dict)
    service: str = "litellm"
    # Production embed.default is the local bge-m3, 1024 dimensions natively (the RAG clients' contract; a request must not
    # carry `dimensions`). The staging mock answers 1536 unless a request asks for another size.
    embed_dims: int = 1024

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def production(self):
        return self.target == "prod"


def dotenv(path):
    values = {}
    if path and Path(path).is_file():
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("'\"")
    return values


def make_profile(a):
    if a.target == "stage":
        project = a.project or "gateway-upgrade-stage"
        if not STAGE_PROJECT.fullmatch(project):
            raise GateError(f"--project {project!r} is not an isolated staging project")
        drill = project.startswith("gateway-rollout-drill")
        port = a.port or (4410 if drill else 4400)
        edge_port = a.edge_port or (14453 if drill else 14443)
        files = [ROOT / "compose.staging.yaml", ROOT / "compose.staging-ops.yaml"] + ([ROOT / "ops/rollout/drill.override.yaml"] if drill else [])
        # A rehearsal in `public` exercises neither the schema-qualified SQL nor the search_path every production
        # statement depends on, so DB_SCHEMA moves the drill onto production's layout. The config follows the mount the
        # drill's gateway actually loads, so the spend-flush wait is derived from the batch interval it really runs.
        schema = os.environ.get("DB_SCHEMA", "public")
        config = ROOT / ("ops/rollout/drill.config.yaml" if drill else "ops/staging/config.yaml")
        profile = Profile("stage", project, files, ROOT / "ops/staging/staging.env", f"{project}-litellm-1", f"{project}-caddy-1",
                          edge_port, port, schema, list(a.watch), config,
                          {"STAGING_GATEWAY_PORT": str(port), "DRILL_EDGE_PORT": str(edge_port), "DB_SCHEMA": schema},
                          embed_dims=1536)
    else:
        env_file = Path(a.env_file) if a.env_file else ROOT / ".env"
        merged = {**dotenv(env_file), **os.environ}
        profile = Profile("prod", a.project or "llm-gateway", [ROOT / "docker-compose.yml"], env_file, "llm-gateway", "llm-caddy",
                          a.edge_port or 8443, a.port or 4000, merged.get("DB_SCHEMA", "litellm"), RAG_CONSUMERS + list(a.watch),
                          ROOT / "src/config.yaml")
    ident(profile.schema)
    refuse_production(profile)
    return profile


def refuse_production(profile):
    marker = profile.gateway == "llm-gateway" or profile.project == "llm-gateway" or profile.port == 4000 or profile.edge_port == 8443
    if (marker or profile.production) and not ALLOW_PRODUCTION:
        raise GateError("refusing to operate on production (llm-gateway / port 4000 / edge 8443) without --target prod --allow-production")


def compose_argv(p):
    argv = ["docker", "compose", "--project-directory", str(ROOT), "-p", p.project, "--env-file", str(p.env_file)]
    for f in p.compose_files:
        argv += ["-f", str(f)]
    return argv


def compose(p, *args, **kw):
    env = {**p.extra_env, **kw.pop("env", {})}
    return run(compose_argv(p) + list(args), env=env, **kw)


_config_cache = {}


def compose_config(p):
    """Interpolated compose model, held in memory only: on production it carries real secrets."""
    if p.project not in _config_cache:
        config = json.loads(compose(p, "config", "--format", "json", timeout=120).stdout)
        for svc in config.get("services", {}).values():
            for key, value in (svc.get("environment") or {}).items():
                if value and re.search(r"KEY|PASSWORD|SECRET|TOKEN|SALT|URL", key) and len(str(value)) >= 8:
                    SECRETS.add(str(value))
        _config_cache[p.project] = config
    return _config_cache[p.project]


def service_env(p, service):
    return compose_config(p)["services"][service].get("environment") or {}


def master_key(p):
    key = service_env(p, p.service).get("LITELLM_MASTER_KEY")
    if not key:
        raise GateError("LITELLM_MASTER_KEY is not set for the gateway service")
    SECRETS.add(key)
    return key


def pg_env(p):
    if p.target == "stage":
        pg = service_env(p, "postgres")
        env = {"PGHOST": "postgres", "PGPORT": "5432", "PGUSER": pg["POSTGRES_USER"], "PGPASSWORD": pg["POSTGRES_PASSWORD"],
               "PGDATABASE": pg["POSTGRES_DB"]}
    else:
        merged = {**dotenv(p.env_file), **os.environ}
        missing = [k for k in ("DB_USER", "DB_PASSWORD", "DB_DATABASE") if not merged.get(k)]
        if missing:
            raise GateError(f"maintenance database credentials missing: {', '.join(missing)}")
        env = {"PGHOST": merged.get("DB_HOST", "host.docker.internal"), "PGPORT": merged.get("DB_PORT", "5432"),
               "PGUSER": merged["DB_USER"], "PGPASSWORD": merged["DB_PASSWORD"], "PGDATABASE": merged["DB_DATABASE"]}
    SECRETS.add(env["PGPASSWORD"])
    ident(env["PGDATABASE"])
    return env


def pg_network(p):
    return ["--network", f"{p.project}_default"] if p.target == "stage" else ["--add-host", "host.docker.internal:host-gateway"]


_helpers = set()


def pg_helper(p):
    """One long-lived PostgreSQL 17 client container per run: `docker run` costs seconds, `docker exec` does not.
    Credentials enter it as environment variables by name, never as argv."""
    name = f"{p.project}-rollout-pg"
    if name not in _helpers:
        env = pg_env(p)
        docker("rm", "-f", name, check=False)
        argv = ["docker", "run", "-d", "--name", name, *pg_network(p)]
        for key in env:
            argv += ["-e", key]
        run(argv + [PG_IMAGE, "sleep", "7200"], env=env, timeout=300)
        _helpers.add(name)
        atexit.register(lambda: subprocess.run(["docker", "rm", "-f", name], capture_output=True))
    return name


def psql(p, sql=None, *, db=None, stdin=None, flags=(), timeout=300):
    """Prisma's diff script names no schema and a bare session resolves names in `public`. The session therefore carries the
    profile's schema (staging: public, production: litellm) for every statement, whoever wrote it."""
    argv = ["docker", "exec", "-i", "-e", f"PGOPTIONS=-c search_path={ident(p.schema)}"] + (["-e", f"PGDATABASE={ident(db)}"] if db else []) + [pg_helper(p)]
    argv += ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", *flags] + (["-c", sql] if sql is not None else ["-f", "-"])
    return run(argv, input=stdin, timeout=timeout).stdout


def compose_run(p, service, args=(), *, entrypoint=None, env=None, volumes=(), publish=None, name=None, detach=False, timeout=600):
    argv = ["run", "--no-deps"] + (["-d"] if detach else ["-T", "--rm"])
    if name:
        argv += ["--name", name]
    if publish:
        argv += ["-p", publish]
    for volume in volumes:
        argv += ["-v", volume]
    for key, value in (env or {}).items():
        argv += ["-e", f"{key}={value}"]
    if entrypoint:
        argv += ["--entrypoint", entrypoint]
    argv += [service, *args]
    return compose(p, *argv, timeout=timeout)


# ----------------------------------------------------------- SQL helpers ----

# Present in both 1.77.7 and 1.106.0, so their absence means the session is not
# looking at the gateway's schema at all rather than that the upgrade moved them.
CORE_TABLES = ("LiteLLM_VerificationToken", "LiteLLM_SpendLogs", "LiteLLM_TeamTable")


def database_gate(snapshot, schema):
    """Whether the preflight snapshot really is the gateway schema, and what to tell the operator."""
    counts = snapshot["counts"]
    missing = [table for table in CORE_TABLES if table not in counts]
    if missing:
        return False, (f"schema {schema} holds {len(counts)} tables but not {', '.join(missing)}: "
                       f"the session is not resolving names in the gateway schema. "
                       f"Check DB_SCHEMA and the ?schema= in DATABASE_URL")
    return True, f"reachable via a disposable client; {len(counts)} tables, {sum(counts.values())} rows"


SNAPSHOT_SQL = """
SELECT json_build_object(
  'counts', (SELECT coalesce(json_object_agg(t.rel, t.n), '{}'::json) FROM (
      SELECT c.relname AS rel,
             (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', n.nspname, c.relname), false, true, '')))[1]::text::bigint AS n
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      WHERE n.nspname = '__S__' AND c.relkind = 'r') t),
  'spend', (SELECT coalesce(json_object_agg(t.rel, t.s), '{}'::json) FROM (
      SELECT c.relname AS rel,
             (xpath('/row/s/text()', query_to_xml(format('select coalesce(round(sum(spend)::numeric, 9), 0) as s from %I.%I', n.nspname, c.relname), false, true, '')))[1]::text AS s
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
      JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'spend' AND NOT a.attisdropped
           AND a.atttypid IN ('float8'::regtype, 'float4'::regtype, 'numeric'::regtype, 'int8'::regtype, 'int4'::regtype)
      WHERE n.nspname = '__S__' AND c.relkind = 'r') t))
"""


def snapshot(p, db=None, schema=None):
    return json.loads(psql(p, SNAPSHOT_SQL.replace("__S__", ident(schema or p.schema)), db=db))


def snapshot_diff(before, after, *, allow_new_tables=False):
    """Row counts and spend sums that differ. Tables only present in `after` are fine when allowed."""
    problems = []
    for table, count in before["counts"].items():
        if after["counts"].get(table) != count:
            problems.append(f"{table} rows {count} -> {after['counts'].get(table)}")
    if not allow_new_tables:
        problems += [f"{t} unexpected table" for t in after["counts"] if t not in before["counts"]]
    for table, spend in before["spend"].items():
        other = after["spend"].get(table)
        if other is None or abs(float(spend) - float(other)) > 1e-6 * max(1.0, abs(float(spend))):
            problems.append(f"{table} spend {spend} -> {other}")
    return problems


def db_now(p):
    return psql(p, "SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US')").strip()


def ledger_delta(p, since, db=None, exclude_keys=()):
    """Ledger/identity rows written after `since`, ignoring this tool's own validation team and key. The smoke request
    writes a spend-log row and a daily-spend row under the validation key's hash (the daily table has no team column);
    the tool records that hash before sending the request, so any other writer still shows up."""
    if not STAMP.fullmatch(since):
        raise GateError("bad timestamp")
    s = ident(p.schema)
    like = f"NOT LIKE '{VALIDATION_PREFIX}%'"
    if not all(KEY_HASH.fullmatch(k) for k in exclude_keys):
        raise GateError("bad key hash")
    ours = "".join(f", '{k}'" for k in exclude_keys)
    return json.loads(psql(p, f"""SELECT json_build_object(
      'spend_logs', (SELECT count(*) FROM "{s}"."LiteLLM_SpendLogs" WHERE "startTime" >= '{since}' AND coalesce(api_key, '') NOT IN (''{ours})),
      'keys', (SELECT count(*) FROM "{s}"."LiteLLM_VerificationToken" WHERE created_at >= '{since}' AND coalesce(key_alias, '') {like}),
      'teams', (SELECT count(*) FROM "{s}"."LiteLLM_TeamTable" WHERE created_at >= '{since}' AND coalesce(team_alias, '') {like}),
      'users', (SELECT count(*) FROM "{s}"."LiteLLM_UserTable" WHERE created_at >= '{since}'),
      'daily_spend', (SELECT count(*) FROM "{s}"."LiteLLM_DailyUserSpend" WHERE updated_at >= '{since}' AND coalesce(api_key, '') NOT IN (''{ours})))""", db=db))


def classify_migration(sql):
    """Split a Prisma diff script into statements and return those that could lose data."""
    statements = [s.strip() for s in re.sub(r"--[^\n]*", "", sql).split(";") if s.strip()]
    safe = (r"^CREATE TABLE ", r"^CREATE (UNIQUE )?INDEX ", r"^DROP INDEX ", r"^CREATE TYPE ", r"^ALTER TABLE .* ADD ")
    blocked = []
    for statement in statements:
        flat = " ".join(statement.split())
        bare = re.sub(r"'[^']*'|\"[^\"]*\"", "", flat)
        bare = re.sub(r"\bON (DELETE|UPDATE) (SET NULL|SET DEFAULT|CASCADE|RESTRICT|NO ACTION)", "", bare, flags=re.I)  # foreign-key actions
        risky = re.search(r"\b(DROP (TABLE|COLUMN|TYPE|SCHEMA|CONSTRAINT)|TRUNCATE|DELETE|RENAME|ALTER COLUMN|SET NOT NULL|UPDATE)\b", bare, re.I)
        if risky or not any(re.match(rx, flat, re.I) for rx in safe):
            blocked.append(flat)  # whole: the waiver reads this text, and a cut one hides the unsafe clause
    return len(statements), blocked


def split_clauses(text):
    """The comma-separated clauses of an ALTER TABLE, ignoring commas inside quotes or parentheses."""
    parts, current, depth, quote = [], [], 0, ""
    for ch in text:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(ch)
    parts.append("".join(current).strip())
    return [part for part in parts if part]


DROP_COLUMN = re.compile(r'^DROP COLUMN "([^"]+)"$', re.I)


def waivable_drops(statement):
    """(table, column) for every column this statement drops, or None if it does anything else unsafe.

    Dropping a column has to be the ONLY reason the statement was blocked. One ALTER TABLE carries several clauses,
    so a waiver that looked at the first one would also wave through a RENAME or an ALTER COLUMN beside it."""
    head = re.match(r'^ALTER TABLE "([^"]+)"\s+(.*)$', statement.strip(), re.I | re.S)
    if not head:
        return None
    table, drops = head.group(1), []
    for clause in split_clauses(head.group(2)):
        dropped = DROP_COLUMN.match(clause)
        if dropped:
            drops.append((table, dropped.group(1)))
        elif not clause.upper().startswith("ADD "):
            return None
    return drops or None


def waive_dropped_columns(blocked, named, is_empty):
    """Split blocked statements into those still blocked and the columns waived, with evidence read per column.

    Both halves are required, and neither is the operator's word alone: the column has to be one they named, and
    the live column has to hold no value. A statement keeps its block unless every column it drops clears both."""
    remaining, waived = [], []
    for statement in blocked:
        drops = waivable_drops(statement)
        named_by_operator = drops and all(f"{table}.{column}".lower() in named for table, column in drops)
        if named_by_operator and all(is_empty(table, column) for table, column in drops):
            waived.extend(drops)
        else:
            remaining.append(statement)
    return remaining, waived


def column_is_empty(p, table, column):
    """Whether the live column holds no value at all. The evidence for a waiver, read from the database, not asserted."""
    return psql(p, f'SELECT count(*) FROM "{ident(p.schema)}"."{ident(table)}" WHERE "{ident(column)}" IS NOT NULL').strip() == "0"


def duplicate_sql(schema, table, columns):
    """Groups of rows sharing one unique key. PostgreSQL treats NULLs as distinct in a unique index, so only
    rows with every key column set can ever conflict; counting the NULL group would block a valid migration."""
    groups = ", ".join(f'"{ident(c)}"' for c in columns)
    present = " AND ".join(f'"{ident(c)}" IS NOT NULL' for c in columns)
    return f'SELECT count(*) FROM (SELECT 1 FROM "{ident(schema)}"."{ident(table)}" WHERE {present} GROUP BY {groups} HAVING count(*) > 1) d'


def parse_unique(schema_text):
    """(table, [columns]) for every @@unique and field-level @unique in a Prisma schema."""
    found = []
    for model, body in re.findall(r"^model\s+(\w+)\s*\{(.*?)^\}", schema_text, re.M | re.S):
        for columns in re.findall(r"@@unique\(\s*\[([^\]]+)\]", body):
            found.append((model, [c.strip() for c in columns.split(",")]))
        for line in body.splitlines():
            field_match = re.match(r"\s*(\w+)\s+\S+.*@unique\b", line)
            if field_match and not line.strip().startswith("@@"):
                found.append((model, [field_match.group(1)]))
    return found


# --------------------------------------------------------------- journal ----

class Journal:
    def __init__(self, directory):
        self.dir = Path(directory)
        self.path = self.dir / "journal.json"
        self.d = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {"events": []}

    @property
    def phase(self):
        return self.d.get("phase")

    def save(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=2, sort_keys=True), encoding="utf-8")
        for attempt in range(20):  # Windows: a scanner or indexer can briefly hold the fresh temp file and refuse the rename
            try:
                return os.replace(tmp, self.path)
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.25)

    def set(self, **values):
        self.d.update(values)
        self.save()

    def require(self, *phases):
        if self.phase not in phases:
            raise GateError(f"out of order: journal phase is {self.phase!r}, this step needs {' or '.join(phases)}")

    def gate(self, name, ok, detail="", waived=False):
        self.d["events"].append({"t": now_utc(), "gate": name, "ok": bool(ok), "waived": waived, "detail": redact(detail)})
        self.save()
        print(f"{'WAIVE' if waived else 'PASS ' if ok else 'FAIL '} {name}: {redact(detail)}", flush=True)
        if not ok:
            raise GateError(f"gate {name} failed")

    def latest(self, name):
        events = [e for e in self.d["events"] if e["gate"] == name]
        return events[-1] if events else None

    def missing_gates(self, required):
        return [g for g in required if not (self.latest(g) or {}).get("ok")]


def choose_rollback(j):
    """The journal decides the path. Once admission reopened, only the ledger-preserving path exists."""
    return "post" if j.d.get("opened_at") or j.phase in ("open", "post_preserved") else "pre"


def ledger_safe(j):
    """A database swap is allowed only if no new ledger rows exist, or they are preserved AND replayed."""
    if j.d.get("delta_zero_verified"):
        return True
    kept = j.d.get("preserved") or {}
    return bool(kept.get("verified") and kept.get("replayed"))


def open_journal(a, p, create=False):
    state = Path(a.state_dir)
    latest = state / "LATEST"
    if create:
        if latest.is_file() and not a.new_run:
            last = Journal(state / latest.read_text().strip())
            if last.phase not in (None, "rolled_back_pre", "rolled_back_post", "open"):
                raise GateError(f"run {last.d.get('run_id')} is unfinished in phase {last.phase}; finish or roll it back (or --new-run)")
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        state.mkdir(parents=True, exist_ok=True)
        latest.write_text(run_id)
        j = Journal(state / run_id)
        j.set(run_id=run_id, target=p.target, project=p.project, created=now_utc(), phase=None)
        return j
    run_id = a.run or (latest.read_text().strip() if latest.is_file() else None)
    if not run_id:
        raise GateError("no run recorded; start with: preflight")
    j = Journal(state / run_id)
    if j.d.get("project") != p.project:
        raise GateError(f"run {run_id} belongs to project {j.d.get('project')}, not {p.project}")
    return j


# ----------------------------------------------------------------- drain ----

def consumer_state(name):
    return inspect(name, "{{.Id}} {{.State.StartedAt}} {{.RestartCount}} {{.State.Running}}")


def drain_core(p, j, tag, grace):
    """Close every admission path, in order: LAN edge, then the raw published gateway port."""
    j.set(**{f"{tag}_started": now_utc()})
    edge_up = running(p.edge)
    if edge_up:
        docker("stop", "-t", "30", p.edge, timeout=90)
    j.gate(f"{tag}_edge_closed", not running(p.edge) and not tcp_open(p.edge_port),
           f"edge {p.edge} {'stopped' if edge_up else 'was not running'}; port {p.edge_port} refuses connections")
    began = time.monotonic()
    if running(p.gateway):
        docker("stop", "-t", str(grace), p.gateway, timeout=grace + 240)
    elapsed = time.monotonic() - began
    closed = not running(p.gateway) and not tcp_open(p.port) and http("GET", p.url + "/health/liveliness", timeout=4)[0] is None
    j.gate(f"{tag}_raw_closed", closed,
           f"{p.gateway} stopped in {elapsed:.1f}s of {grace}s grace; raw port {p.port} refuses connections "
           f"(rag-* clients reach this port directly, not through Caddy)")
    consumers = j.d.get("consumers") or {}
    if not consumers:
        j.gate(f"{tag}_consumers_untouched", True, "no raw-port consumer containers are configured for this target")
    for name, before in consumers.items():
        j.gate(f"{tag}_consumers_untouched", before == consumer_state(name),
               f"{name} unchanged (inspect only, never stopped or reconfigured)")


def ledger_marker(p):
    s = ident(p.schema)
    return psql(p, f"""SELECT count(*) || '/' || coalesce(max("startTime")::text, '') || '/' ||
        (SELECT coalesce(round(sum(spend)::numeric, 9), 0) FROM "{s}"."LiteLLM_VerificationToken")
        FROM "{s}"."LiteLLM_SpendLogs" """).strip()


# Spend reaches the database only when a batch lands, so an idle ledger proves an empty in-memory queue only once a whole
# interval, plus the jitter LiteLLM adds to each tick and a margin for the 5 s poll and clock skew, passed without a write.
BATCH_JITTER, QUIET_MARGIN = 5, 15


def batch_interval(p):
    """Seconds between spend batch writes in the profile's gateway config (LiteLLM's own default is 10)."""
    if not p.config_file.is_file():
        raise GateError(f"{p.config_file} not found, so the spend batch interval is unknown; pass --quiet-for")
    found = re.search(r"^\s*proxy_batch_write_at:\s*[\"']?(\d+)", p.config_file.read_text(encoding="utf-8"), re.M)
    return int(found.group(1)) if found else 10


def quiet_seconds(p, override=None):
    return override if override is not None else batch_interval(p) + BATCH_JITTER + QUIET_MARGIN


def quiet_wait(p, quiet_for, timeout):
    """For an image without shutdown spend flush: wait until the ledger has been idle, then drain."""
    last, since, deadline = None, time.monotonic(), time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = ledger_marker(p)
        if current != last:
            last, since = current, time.monotonic()
        elif time.monotonic() - since >= quiet_for:
            return time.monotonic() - since
        time.sleep(5)
    raise GateError(f"ledger never idle for {quiet_for}s within {timeout}s; nothing was drained, retry in a quieter moment")


def cmd_drain(p, j, a):
    j.require("preflight")
    if a.quiet_first or not j.d["gateway"]["is_target_image"]:
        quiet = quiet_seconds(p, a.quiet_for)
        idle = quiet_wait(p, quiet, a.quiet_timeout)
        j.gate("drain_quiet_before_stop", True, f"ledger idle {idle:.0f}s (needed {quiet}s) before closing admission (image without shutdown spend flush)")
    drain_core(p, j, "drain", a.grace)
    j.set(phase="drained")


# ----------------------------------------------------------------- flush ----

def redis_buffers(p):
    url = service_env(p, p.service).get("REDIS_URL")
    if not url:
        return None
    scan = 'redis-cli -u "$REDIS_URL" --scan --pattern "litellm_*buffer*"'
    if p.target == "stage":
        image = compose_config(p)["services"]["redis"]["image"]
        net = ["--network", f"{p.project}_default"]
    else:
        image = inspect("redis", "{{.Config.Image}}")
        net = ["--add-host", "host.docker.internal:host-gateway"]
    out = run(["docker", "run", "--rm", *net, "-e", "REDIS_URL", "--entrypoint", "sh", image, "-c", scan], env={"REDIS_URL": url}, timeout=120)
    return [k for k in out.stdout.split() if k]


def flush_core(p, j, tag, since, settle, waive_old_image=False):
    """The target image flushes spend counters and the spend-log queue inside its own shutdown; prove it happened."""
    code, oom, up = (inspect(p.gateway, "{{.State.ExitCode}} {{.State.OOMKilled}} {{.State.Running}}") or "? ? ?").split()
    j.gate(f"{tag}_graceful_exit", code == "0" and oom == "false" and up == "false",
           f"exit code {code}, OOMKilled={oom}, running={up}; 137 would mean SIGKILL before the shutdown flush finished")
    logs = docker("logs", "--since", since, p.gateway, check=False)
    bad = FLUSH_ERRORS.findall((logs.stdout or "") + (logs.stderr or ""))
    j.gate(f"{tag}_no_errors", not bad, "no flush or shutdown error markers in gateway logs since the drain began" if not bad else f"markers: {sorted(set(bad))}")
    if inspect(p.gateway, "{{.Image}}") != j.d["gateway"]["target_image_id"]:
        j.gate(f"{tag}_native_shutdown_flush", waive_old_image,
               "OLD IMAGE: 1.77.7 proxy_shutdown_event only disconnects Prisma; spend completed since the last batch write "
               f"(proxy_batch_write_at {batch_interval(p)} s plus up to {BATCH_JITTER} s of jitter) is held in memory, not flushed, and lost at stop. "
               "Waive only with --accept-old-image-spend-risk", waived=waive_old_image)
    left = redis_buffers(p)
    j.gate(f"{tag}_redis_buffers_empty", not left,
           "no litellm_*buffer* keys left in the gateway Redis database" if left is not None else "gateway configured without Redis")
    first = snapshot(p)
    time.sleep(settle)
    second = snapshot(p)
    diff = snapshot_diff(first, second)
    j.gate(f"{tag}_ledger_quiescent", not diff, f"ledger identical across {settle}s (a live second writer would change it); {len(second['counts'])} tables")
    return second


def cmd_flush(p, j, a):
    j.require("drained")
    j.set(pre_backup_snapshot=flush_core(p, j, "flush", j.d["drain_started"], a.settle, a.accept_old_image_spend_risk), phase="flushed")


# ---------------------------------------------------------------- backup ----

def restore_into(p, dump, new_db):
    """Create an empty database and restore the exported dump into it with the repository's own restore.sh."""
    psql(p, f'CREATE DATABASE "{ident(new_db)}"', db="postgres")
    env = {**pg_env(p), "PGTARGETDATABASE": new_db, "PGSCHEMA": p.schema}
    argv = ["docker", "run", "--rm", *pg_network(p), "-v", f"{ROOT / 'ops' / 'backup'}:/ops:ro", "-v", f"{Path(dump).parent}:/export:ro"]
    for name in env:
        argv += ["-e", name]
    run(argv + [PG_IMAGE, "bash", "/ops/restore.sh", f"/export/{Path(dump).name}"], env=env, timeout=900)
    return snapshot(p, db=new_db)


def do_backup(p, j, label, expect):
    """backup.sh once-mode, export the dump to the host, restore the exported copy into a scratch database and compare."""
    out = Path(j.dir) / f"{label}.dump"
    started = db_now(p)  # rows written from here on are replayed on the post-traffic path; a wider window only repeats rows
    script = ('/ops/backup.sh once && f=$(ls -1 /backups/${PGDATABASE}_${PGSCHEMA}_*.dump | sort | tail -1) && '
              'cp "$f" /export/%s.dump && sha256sum /export/%s.dump | cut -d" " -f1 && basename "$f"' % (label, label))
    lines = compose_run(p, "backup", ["-c", script], entrypoint="bash", volumes=[f"{j.dir}:/export"]).stdout.split()
    if not any('"outcome":"success"' in line for line in lines):
        raise GateError("backup.sh once did not report success")
    digest, source = lines[-2:]
    ok = out.is_file() and out.stat().st_size > 0 and hashlib.sha256(out.read_bytes()).hexdigest() == digest
    prefix = "backup" if label == "pre-cutover" else "preserve"
    j.gate(f"{prefix}_exported", ok, f"{source} -> {out.name} sha256 {digest[:16]} {out.stat().st_size} bytes (copy leaves the docker volume)")
    scratch = ident(f"rollout_verify_{j.d['run_id'][-6:]}_{prefix}")
    try:
        restored = restore_into(p, out, scratch)
        diff = snapshot_diff(expect, restored)
        j.gate(f"{prefix}_restore_verified", not diff,
               f"restore.sh into empty {scratch}: {len(restored['counts'])} tables, row counts and spend sums equal to the source" if not diff else "; ".join(diff[:5]))
    finally:
        psql(p, f'DROP DATABASE IF EXISTS "{scratch}"', db="postgres")
    return {"file": str(out), "sha256": digest, "volume_file": source, "at": started}


def cmd_backup(p, j, a):
    j.require("flushed")
    result = do_backup(p, j, "pre-cutover", j.d["pre_backup_snapshot"])
    j.set(backup=result, backup_at=result["at"], phase="backed_up")


# --------------------------------------------------------------- migrate ----

PROBE = r"""
import hashlib, json, os, re
import prisma.models as m
def sha(path): return hashlib.sha256(open(path, 'rb').read()).hexdigest()
pkg = os.path.dirname(m.__file__)
schema = open('/app/schema.prisma', encoding='utf-8').read()
names = re.findall(r'^model\s+(\w+)', schema, re.M)
print(json.dumps({'app': sha('/app/schema.prisma'), 'proxy': sha('/app/.venv/lib/python3.13/site-packages/litellm/proxy/schema.prisma'),
  'client': sha(os.path.join(pkg, 'schema.prisma')), 'models': names, 'client_missing': [n for n in names if not hasattr(m, n)], 'schema': schema}))
"""
DIFF = r"""
import os, subprocess, sys
r = subprocess.run(['/app/.venv/bin/prisma', 'migrate', 'diff', '--from-url', os.environ['DATABASE_URL'],
                    '--to-schema-datamodel', '/app/schema.prisma', '--script'], capture_output=True, text=True)
sys.stdout.write(r.stdout); sys.stderr.write(r.stderr); sys.exit(r.returncode)
"""


def provider_probe_free(config_text):
    """False when the config turns on LiteLLM's background health checks: they call every model with a real prompt."""
    return not re.search(r"^\s*background_health_checks:\s*(true|yes|on|1)\b", config_text, re.I | re.M)


def neutral_env():
    return {**{k: NEUTRAL for k in NEUTRAL_ENV}, "GATEWAY_LANGSMITH_ENABLED": "false"}


def prisma_diff(p):
    return compose_run(p, p.service, ["-c", DIFF], entrypoint="/app/.venv/bin/python", env=neutral_env(), timeout=300).stdout


def cmd_migrate(p, j, a):
    j.require("backed_up")
    image = service_env(p, p.service).get("LITELLM_IMAGE")
    try:
        validate_image(image)
    except ValueError as exc:
        raise GateError(str(exc))
    ids = docker("image", "inspect", "--format", "{{.Id}} {{json .RepoDigests}}", image).stdout
    j.gate("migrate_target_image", VERIFIED_DIGEST in ids, f"{image.split('@')[0]} at the pinned signed digest {VERIFIED_DIGEST[:19]}... is present locally")
    info = json.loads(docker("run", "--rm", "--network", "none", "--entrypoint", "/app/.venv/bin/python", image, "-c", PROBE, timeout=180).stdout)
    j.gate("migrate_target_schema", info["app"] == info["proxy"] == info["client"] == TARGET_SCHEMA_SHA256 and not info["client_missing"],
           f"schema.prisma app, proxy and generated client share sha256 {info['app'][:16]} = pinned; the client defines all {len(info['models'])} models")
    sql = prisma_diff(p)
    total, blocked = classify_migration(sql)
    named = {value.lower() for value in (getattr(a, "accept_dropped_column", None) or [])}
    waived = []
    if blocked and named:
        blocked, waived = waive_dropped_columns(blocked, named, lambda table, column: column_is_empty(p, table, column))
    evidence = ", ".join(f"{table}.{column} holds no value" for table, column in waived)
    j.gate("migrate_script_safe", not blocked,
           f"BLOCKED: {[statement[:140] for statement in blocked[:4]]}" if blocked else
           f"{total} statements, additive only (CREATE, ADD, DROP INDEX)" if not waived else
           f"{total} statements; dropped columns waived on evidence: {evidence}", waived=bool(waived))
    live_cols = json.loads(psql(p, f"""SELECT coalesce(json_object_agg(table_name, cols), '{{}}') FROM (SELECT table_name, json_agg(column_name) cols
        FROM information_schema.columns WHERE table_schema = '{ident(p.schema)}' GROUP BY table_name) t"""))
    conflicts = []
    for table, columns in parse_unique(info["schema"]):
        usable = [c for c in columns if c in live_cols.get(table, [])]
        if usable:
            dup = psql(p, duplicate_sql(p.schema, table, usable)).strip()
            if dup != "0":
                conflicts.append(f"{table}({','.join(usable)}) x{dup}")
    j.gate("migrate_unique_preflight", not conflicts, "no duplicate rows under any new or existing unique key" if not conflicts else f"duplicates: {conflicts}")
    before = snapshot(p)
    j.set(phase="migrating", migrate_started=now_utc(), target_models=len(info["models"]))  # recorded BEFORE any change
    if total:
        psql(p, None, stdin=sql, flags=["--single-transaction"], timeout=600)
    remaining, _ = classify_migration(prisma_diff(p))
    j.gate("migrate_in_sync", remaining == 0, "prisma migrate diff against the target schema is empty after the migration" if remaining == 0 else f"{remaining} statements still pending")
    after = snapshot(p)
    diff = snapshot_diff(before, after, allow_new_tables=True)
    j.gate("migrate_rows_preserved", not diff, f"every pre-existing table keeps its row count and spend sum ({len(before['counts'])} tables before, {len(after['counts'])} after)" if not diff else "; ".join(diff[:5]))
    j.set(phase="migrated", post_migrate_snapshot=after)


# -------------------------------------------------------------- validate ----

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def validation_name(p):
    return f"{p.project}-litellm-validate"


def teardown_validation(p):
    name = validation_name(p)
    if inspect(name, "{{.Id}}"):
        docker("stop", "-t", "60", name, check=False, timeout=120)
        docker("rm", "-f", name, check=False)


def cmd_validate(p, j, a):
    """Provider-neutral instance: same image, config and database, no real credentials, only a private loopback port."""
    j.require("migrated", "validated")
    key = master_key(p)
    since = j.d.get("validation_since") or j.d["backup_at"]
    teardown_validation(p)
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    team = token = None
    compose_run(p, p.service, [], name=validation_name(p), publish=f"127.0.0.1:{port}:4000", detach=True,
                env={**neutral_env(), "GATEWAY_EVENT_LOG": "/tmp/cutover-validation-events.jsonl"})
    try:
        values = dict(e.split("=", 1) for e in json.loads(inspect(validation_name(p), "{{json .Config.Env}}")) if "=" in e)
        wrong = [k for k in NEUTRAL_ENV if k in values and values[k] != NEUTRAL]
        j.gate("validate_neutral_credentials", not wrong, "every provider credential in the validation instance is the neutral marker; no paid call can authenticate")
        ports = json.loads(inspect(validation_name(p), "{{json .NetworkSettings.Ports}}") or "{}")
        hosts = {b["HostPort"] for binds in ports.values() for b in (binds or [])}
        j.gate("validate_unpublished", hosts == {str(port)}, f"only private loopback port {port} is published; not raw {p.port}, not edge {p.edge_port}")
        if not wait_ready(base, 300):
            raise GateError("validation instance never became ready")
        j.gate("validate_liveness", http("GET", base + "/health/liveliness")[0] == 200, "GET /health/liveliness 200")
        status, body = http("GET", base + "/health/readiness")
        db_state = json.loads(body).get("db") if body else None
        j.gate("validate_readiness", status == 200 and db_state == "connected", f"GET /health/readiness {status}, db {db_state} (the probe invokes no provider)")
        tables = int(psql(p, f"SELECT count(*) FROM information_schema.tables WHERE table_schema = '{ident(p.schema)}'"))
        j.gate("validate_database", tables >= j.d["target_models"], f"{tables} tables in schema {p.schema}; the target schema defines {j.d['target_models']}")
        anon = http("GET", base + "/v1/models")[0]
        bad = http("GET", base + "/v1/models", key="sk-not-a-real-key")[0]
        status, body = http("GET", base + "/v1/models", key=key)
        names = {m["id"] for m in json.loads(body)["data"]} if status == 200 else set()
        j.gate("validate_auth", anon in (401, 403) and bad in (401, 403) and status == 200, f"no key {anon}, wrong key {bad}, master key {status}")
        config_text = p.config_file.read_text(encoding="utf-8")
        listed = re.findall(r"^\s*-\s*model_name:\s*([^\s#]+)", config_text, re.M)
        expected = {name.strip("'\"") for name in listed if "*" not in name}
        j.gate("validate_models", bool(expected) and expected <= names,
               f"all {len(expected)} aliases in {p.config_file.name} are served" if expected <= names else f"missing {sorted(expected - names)}")
        j.gate("validate_no_provider_probes", provider_probe_free(config_text),
               f"{p.config_file.name} does not enable background_health_checks, which would send prompts to every provider on a timer; "
               "this tool requests only /health/liveliness and /health/readiness, neither of which invokes a provider")
        chat = sorted(n for n in expected if not n.startswith("embed"))[0]
        tag = f"{VALIDATION_PREFIX}{j.d['run_id']}-{secrets.token_hex(3)}"
        status, body = http("POST", base + "/team/new", key=key, body={"team_alias": tag, "models": sorted(expected),
                            "metadata": {"guardrail_policy": "strict", "cache_mode": "exact"}})
        team = json.loads(body)["team_id"] if status == 200 else None
        if team:  # recorded before the key exists, so an interrupted validation still leaves its footprint on record
            j.set(validation_teams=sorted({*j.d.get("validation_teams", []), team}))
        status, body = http("POST", base + "/key/generate", key=key, body={"team_id": team, "key_alias": tag})
        token = json.loads(body)["key"] if status == 200 else None
        SECRETS.add(token or "")
        if not (team and token):
            raise GateError("the validation team and key could not be created through the native admin API")
        j.set(validation_keys=sorted({*j.d.get("validation_keys", []), hashlib.sha256(token.encode()).hexdigest()}))  # recorded before any request can write a row
        blocked = http("POST", base + "/v1/chat/completions", key=token, body={"model": chat, "messages": [{"role": "user", "content": "My card is 4111111111111111"}]})
        # gateway_app replaces every native error body with one generic message, so the 400 alone proves nothing about
        # why it was rejected. The guardrail's own telemetry event (metadata only) in the instance's log does.
        out = docker("logs", validation_name(p), check=False)
        attributed = '"kind":"guardrail"' in (out.stdout + out.stderr) and '"reason":"content_blocked"' in (out.stdout + out.stderr)
        j.gate("validate_guardrail", blocked[0] == 400 and attributed,
               "card number answered 400 before routing and the gateway logged guardrail/content_blocked: the Presidio scanner is reachable and enforcing"
               if blocked[0] == 400 and attributed else f"status {blocked[0]}, guardrail content_blocked event logged: {attributed}")
        override = http("POST", base + "/v1/chat/completions", key=token, body={"model": chat, "api_base": "http://fixture.invalid",
                        "messages": [{"role": "user", "content": "hello"}]})
        unauth = http("POST", base + "/v1/chat/completions", body={"model": chat, "messages": [{"role": "user", "content": "hello"}]})
        j.gate("validate_boundary", override[0] == 400 and unauth[0] in (401, 403),
               f"server-owned parameter rejected ({override[0]}: the gateway_app wrapper is the served app), unauthenticated chat {unauth[0]}")
        # Smoke: one request through auth, team policy, guardrail, cache and the provider adapter to the one backend that
        # cannot bill, the local embedding model (the mock in staging). Cloud aliases stay on neutral credentials and are
        # never called; their end-to-end proof is the capped paid runner. embed.default is also the RAG clients' contract.
        status, body = http("POST", base + "/v1/embeddings", key=token, timeout=180,
                            body={"model": "embed.default", "input": "cutover validation smoke sentence"})
        vectors = json.loads(body).get("data", []) if status == 200 else []
        dims = len(vectors[0]["embedding"]) if len(vectors) == 1 else None
        j.gate("validate_smoke_embedding", dims == p.embed_dims,
               f"POST /v1/embeddings embed.default through the gateway returned one vector of {dims} dimensions (expected {p.embed_dims} for {p.target}); no cloud provider was called"
               if dims == p.embed_dims else f"status {status}, dimensions {dims}, expected {p.embed_dims}: the local embedding backend or its route is broken")
    finally:
        if token:
            http("POST", base + "/key/delete", key=key, body={"keys": [token]})
        if team:
            http("POST", base + "/team/delete", key=key, body={"team_ids": [team]})
        teardown_validation(p)
    drained = not tcp_open(p.port) and not tcp_open(p.edge_port) and not running(p.gateway) and not running(p.edge)
    j.gate("validate_still_drained", drained, f"raw port {p.port} and edge port {p.edge_port} still closed; the validation never admitted traffic")
    delta = ledger_delta(p, since, exclude_keys=j.d.get("validation_keys", []))
    j.gate("validate_ledger_clean", not any(delta.values()), f"no spend, key, team or user rows since the final backup apart from this tool's own validation key: {delta}")
    j.set(phase="validated", validated_at=now_utc())


# ---------------------------------------------------------------- reopen ----

def cmd_reopen(p, j, a):
    j.require("validated")
    missing = j.missing_gates(REQUIRED_GATES + (EDGE_GATES if p.edge else []))
    if missing:
        raise GateError(f"refusing to reopen, gates not passed: {missing}")
    j.set(phase="open", delta_zero_verified=False, opened_at=db_now(p), reopens=j.d.get("reopens", []) + [now_utc()])  # recorded BEFORE any port opens
    teardown_validation(p)
    compose(p, "up", "-d", "--no-deps", p.service, timeout=300)
    ready = wait_ready(p.url, 300)
    j.gate("reopen_serving_ready", ready and inspect(p.gateway, "{{.Image}}") == j.d["gateway"]["target_image_id"],
           f"{p.gateway} ready on raw port {p.port}; its image id equals the validated target image")
    compose(p, "up", "-d", "--no-deps", "caddy", timeout=300)
    time.sleep(3)
    j.gate("reopen_edge_listening", tcp_open(p.edge_port), f"edge port {p.edge_port} accepts connections (started last, after the gateway)")
    for name, before in (j.d.get("consumers") or {}).items():
        j.gate("reopen_consumers_untouched", before == consumer_state(name), f"{name} unchanged")
    print("OPEN: traffic admitted. From here only 'rollback' (the ledger-preserving path) applies.")


# -------------------------------------------------------------- rollback ----

REPLAY_ROWS = [("LiteLLM_BudgetTable", "created_at"), ("LiteLLM_OrganizationTable", "created_at"), ("LiteLLM_TeamTable", "created_at"),
               ("LiteLLM_UserTable", "created_at"), ("LiteLLM_VerificationToken", "created_at"), ("LiteLLM_SpendLogs", '"startTime"')]
REPLAY_COUNTERS = [("LiteLLM_VerificationToken", "token"), ("LiteLLM_TeamTable", "team_id"), ("LiteLLM_UserTable", "user_id")]
REPLAY_DAILY = ["LiteLLM_DailyUserSpend", "LiteLLM_DailyTeamSpend", "LiteLLM_DailyTagSpend"]


def columns_of(p, db):
    return json.loads(psql(p, f"""SELECT coalesce(json_object_agg(table_name, cols), '{{}}') FROM (SELECT table_name,
        json_agg(column_name ORDER BY ordinal_position) cols FROM information_schema.columns WHERE table_schema = '{ident(p.schema)}'
        GROUP BY table_name) t""", db=db))


def copy_rows(p, live_db, side_db, table, cols, where, pre="", post="", insert=True, strict=False):
    """COPY the selected live rows into a temp table of the side database, then insert/apply them there."""
    s, listed = ident(p.schema), ", ".join(f'"{ident(c)}"' for c in cols)
    data = psql(p, f'COPY (SELECT {listed} FROM "{s}"."{ident(table)}" WHERE {where}) TO STDOUT', db=live_db)
    conflict = "" if strict else " ON CONFLICT DO NOTHING"
    add = f'INSERT INTO "{s}"."{table}" ({listed}) SELECT {listed} FROM _r{conflict};\n' if insert else ""
    script = (f'BEGIN;\nCREATE TEMP TABLE _r AS SELECT {listed} FROM "{s}"."{table}" WITH NO DATA;\nCOPY _r FROM STDIN;\n{data}\\.\n'
              f'{pre}{add}{post}COMMIT;\n')
    psql(p, None, db=side_db, stdin=script, timeout=600)
    return data.count("\n")


SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def sql_text_array(values):
    """A text[] literal of values this tool wrote into its own journal, refused if any is not shaped like an id."""
    for value in values:
        if not SAFE_IDENTIFIER.fullmatch(value):
            raise GateError(f"journal holds an identifier that is not one: {value!r}")
    return "ARRAY[" + ", ".join(f"'{value}'" for value in values) + "]::text[]"


def policy_value(alias, table, column, schema):
    """How one policy column is read for the comparison.

    A user's `teams` is compared only over teams the restored side already knows. Creating a team on the new stack
    appends its id to an existing user row, and that is new state the replay copies in a moment, not an operator
    changing an old permission; without this the guard reads any post-cutover team as a changed policy."""
    if (table, column) == ("LiteLLM_UserTable", "teams"):
        return (f'(SELECT coalesce(array_agg(x), ARRAY[]::text[]) FROM unnest(coalesce({alias}."teams", ARRAY[]::text[])) x '
                f'WHERE x IN (SELECT "team_id" FROM "{schema}"."LiteLLM_TeamTable"))')
    return f'{alias}."{ident(column)}"'


def policy_guard(schema, table, pk, policy, ignored=()):
    """SQL refusing the replay when a row present on both sides had its policy changed by someone.

    `ignored` are rows this tool created itself, the validation team and key, which are its own footprint and never
    the operator's doing. The ledger delta already skips them; the guard skips them for the same reason."""
    before = ", ".join(policy_value("t", table, column, schema) for column in policy)
    current = ", ".join(policy_value("r", table, column, schema) for column in policy)
    skip = f' AND t."{ident(pk)}" <> ALL ({sql_text_array(list(ignored))})' if ignored else ""
    return f'''DO $$ BEGIN IF EXISTS (
            SELECT 1 FROM "{schema}"."{table}" t JOIN _r r ON t."{ident(pk)}" = r."{ident(pk)}"{skip}
            WHERE to_jsonb(ROW({before})) IS DISTINCT FROM to_jsonb(ROW({current}))
        ) THEN RAISE EXCEPTION 'Existing identity policy changed; use forward recovery';
        END IF; END $$;
'''



def replay_delta(p, live_db, side_db, since, ignore=None):
    """Copy rows written since the final backup into the restored side database, then compare against live."""
    s, live_cols, side_cols = ident(p.schema), columns_of(p, live_db), columns_of(p, side_db)
    moved = {}
    for table, pk in REPLAY_COUNTERS:
        cols = [c for c in live_cols.get(table, []) if c in side_cols.get(table, [])]
        policy = [c for c in cols if c not in (pk, "spend", "model_spend", "blocked", "updated_at")]
        if not policy:
            continue
        # The backup cannot restore old permissions after an operator changed them on the new stack.
        guard = policy_guard(s, table, pk, policy, (ignore or {}).get(table, []))
        copy_rows(p, live_db, side_db, table, cols, "true", insert=False, post=guard)
    for table, column in REPLAY_ROWS:
        cols = [c for c in live_cols.get(table, []) if c in side_cols.get(table, [])]
        if cols:
            moved[table] = copy_rows(p, live_db, side_db, table, cols, f"{column} >= '{since}'")
    for table, pk in REPLAY_COUNTERS:
        # Mirror live for identity tables: spend counters and blocked flags follow live, and rows live no longer
        # has (keys, teams, users removed after cutover) are removed again, so a revoked credential cannot return.
        cols = [c for c in (pk, "spend", "model_spend", "blocked") if c in live_cols.get(table, []) and c in side_cols.get(table, [])]
        sets = ", ".join(f'"{c}" = r."{c}"' for c in cols if c != pk)
        prune = f'DELETE FROM "{s}"."{table}" WHERE "{pk}" NOT IN (SELECT "{pk}" FROM _r);\n'
        update = f'UPDATE "{s}"."{table}" t SET {sets} FROM _r r WHERE t."{pk}" = r."{pk}";\n' if sets else ""
        copy_rows(p, live_db, side_db, table, cols, "true", insert=False, post=prune + update)
    day = since[:10]
    for table in REPLAY_DAILY:
        cols = [c for c in live_cols.get(table, []) if c in side_cols.get(table, [])]
        if cols:
            try:
                copy_rows(p, live_db, side_db, table, cols, f"date >= '{day}'",
                          pre=f"DELETE FROM \"{s}\".\"{table}\" WHERE date >= '{day}';\n", strict=True)
            except GateError:
                raise GateError(f"{table} cannot be replayed losslessly into the old schema; use forward recovery") from None
    problems = []
    for table, column in REPLAY_ROWS:
        if table in moved:
            q = f'SELECT count(*) FROM "{s}"."{table}" WHERE {column} >= \'{since}\''
            if psql(p, q, db=live_db) != psql(p, q, db=side_db):
                problems.append(f"{table} rows since the backup differ")
    for table, _ in REPLAY_COUNTERS:
        flag = " || '/' || count(*) FILTER (WHERE blocked IS TRUE)" if "blocked" in live_cols.get(table, []) and "blocked" in side_cols.get(table, []) else ""
        q = f"SELECT count(*) || '/' || coalesce(round(sum(spend)::numeric, 9), 0){flag} FROM \"{s}\".\"{table}\""
        if psql(p, q, db=live_db) != psql(p, q, db=side_db):
            problems.append(f"{table} rows, spend or blocked flags differ from live")
    return moved, problems


def swap_databases(p, j, live_db, side_db):
    """Rename live -> failed copy and side -> live. Refuses unless new ledger rows are absent, or preserved and replayed."""
    if not ledger_safe(j):
        raise GateError("refusing to swap databases: new ledger rows are neither provably absent nor preserved and replayed")
    failed = ident(f"{live_db}_failed_{j.d['run_id']}")[:63]
    for attempt in range(6):
        try:
            psql(p, None, db="postgres", stdin=f"""SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname IN ('{live_db}', '{side_db}') AND pid <> pg_backend_pid();
                ALTER DATABASE "{live_db}" RENAME TO "{failed}";
                ALTER DATABASE "{side_db}" RENAME TO "{live_db}";""")
            return failed
        except GateError:
            if attempt == 5:
                raise
            time.sleep(3)


def old_argv(o):
    argv = ["docker", "compose", "--project-directory", o["dir"], "-p", o["project"], "--env-file", o["env_file"]]
    for file in o["files"]:
        argv += ["-f", file]
    return argv


def old_stack_ok(old_id, target_id, rehearsal_same):
    """The rollback compose must render an image that exists locally and is not the target. Only a staging rehearsal that
    deliberately reuses the new compose as its 'old' one is exempt: on production a forgotten --old-compose-dir would
    otherwise make 'rollback' start the very image it is meant to leave."""
    return bool(old_id) and (old_id != target_id or rehearsal_same)


def start_old_stack(p, j):
    o = j.d["old_compose"]
    for file, digest in o["hashes"].items():
        if hashlib.sha256(Path(file).read_bytes()).hexdigest() != digest:
            raise GateError(f"old compose file {file} changed since preflight; refusing to start a different 'old' stack")
    run(old_argv(o) + ["up", "-d", "--no-deps", p.service], env=p.extra_env, timeout=300)
    return wait_ready(p.url, 300)


def restore_and_swap(p, j, dump, expect, *, replay):
    live = pg_env(p)["PGDATABASE"]
    side = ident(f"{live}_rb_{j.d['run_id'][-6:]}")[:63]
    psql(p, f'DROP DATABASE IF EXISTS "{side}"', db="postgres")  # a stale copy from an interrupted attempt of this same run
    restored = restore_into(p, dump, side)
    diff = snapshot_diff(expect, restored)
    j.gate("rollback_snapshot_restored", not diff,
           f"{Path(dump).name} restored into {side}: row counts and spend sums equal to the recorded snapshot" if not diff else "; ".join(diff[:5]))
    if replay:
        moved, problems = replay_delta(p, live, side, j.d["backup_at"],
                                       ignore={"LiteLLM_VerificationToken": j.d.get("validation_keys", []),
                                               "LiteLLM_TeamTable": j.d.get("validation_teams", [])})
        j.set(preserved={**j.d["preserved"], "replayed": not problems})
        j.gate("rollback_replay_verified", not problems,
               f"rows since the final backup copied into {side}: {moved}; counters and daily spend match live" if not problems else "; ".join(problems))
    failed = swap_databases(p, j, live, side)
    j.gate("rollback_database_swapped", True, f"{live} is the restored database again; the replaced one is kept as {failed}")
    return failed


def stop_everything(p, j, grace=150):
    teardown_validation(p)
    drain_core(p, j, "rollback_drain", grace)


def rollback_pre(p, j, a):
    stop_everything(p, j, a.grace)
    if j.d.get("backup_at"):
        if j.d.get("migrate_started"):
            # Only this branch overwrites the database, so only this branch needs the ledger to have stood still.
            # Asking before the branch stopped a rollback that was going to restore nothing, with admission closed.
            delta = ledger_delta(p, j.d["backup_at"], exclude_keys=j.d.get("validation_keys", []))
            j.gate("rollback_ledger_untouched", not any(delta.values()), f"no ledger rows since the final backup {delta}; a blind restore is safe on this path only")
            j.set(delta_zero_verified=True)
            restore_and_swap(p, j, j.d["backup"]["file"], j.d["pre_backup_snapshot"], replay=False)
        else:
            diff = snapshot_diff(j.d["pre_backup_snapshot"], snapshot(p))
            j.gate("rollback_database_untouched", not diff, "database never altered; no restore performed")
    j.gate("rollback_old_stack_ready", start_old_stack(p, j), f"old compose started for {p.service}; ready on raw port {p.port}")
    if j.d.get("edge_was_running"):
        docker("start", p.edge)
    for name, before in (j.d.get("consumers") or {}).items():
        j.gate("rollback_consumers_untouched", before == consumer_state(name), f"{name} unchanged")
    j.set(phase="rolled_back_pre", rolled_back_at=now_utc())


def rollback_post(p, j, a):
    """Traffic was admitted. Preserve the ledger first; only then is any recovery allowed."""
    if j.phase != "post_preserved" or not (j.d.get("preserved") or {}).get("verified"):
        stop_everything(p, j, a.grace)
        live = flush_core(p, j, "rollback_flush", j.d["rollback_drain_started"], a.settle)
        j.set(preserved={"verified": False, "replayed": False})
        result = do_backup(p, j, "post-cutover-ledger", live)
        j.set(preserved={**result, "verified": True, "replayed": False}, phase="post_preserved")
    if a.recover == "forward":
        j.set(phase="migrated", validation_since=j.d["preserved"]["at"])
        print("LEDGER PRESERVED. Admission stays closed. Fix the fault, then: validate, reopen (same migrated database).")
    elif a.recover == "old-stack":
        restore_and_swap(p, j, j.d["backup"]["file"], j.d["pre_backup_snapshot"], replay=True)
        j.gate("rollback_old_stack_ready", start_old_stack(p, j), f"old compose started on the restored database; ready on raw port {p.port}")
        j.set(phase="rolled_back_post", rolled_back_at=now_utc())
    else:
        print("LEDGER PRESERVED and admission is closed. Choose: rollback --recover forward | rollback --recover old-stack")


def cmd_rollback(p, j, a):
    if "old_compose" not in j.d:
        raise GateError("preflight never completed for this run; there is nothing recorded to roll back to")
    if j.phase in ("rolled_back_pre", "rolled_back_post"):
        print(f"already {j.phase}")
        return
    (rollback_post if choose_rollback(j) == "post" else rollback_pre)(p, j, a)


# ------------------------------------------------------------- preflight ----

def cmd_preflight(p, j, a):
    compose_config(p)
    image = service_env(p, p.service).get("LITELLM_IMAGE")
    try:
        validate_image(image)
    except ValueError as exc:
        raise GateError(str(exc))
    target_id = inspect(image, "{{.Id}}")
    j.gate("preflight_target_image", bool(target_id), f"pinned target image present locally ({VERIFIED_DIGEST[:19]}...)")
    gw = {"container": p.gateway, "running": running(p.gateway), "image_id": inspect(p.gateway, "{{.Image}}"), "target_image_id": target_id,
          "project_label": inspect(p.gateway, '{{index .Config.Labels "com.docker.compose.project"}}')}
    gw["is_target_image"] = gw["image_id"] == target_id
    j.gate("preflight_gateway_adoptable", gw["image_id"] is None or gw["project_label"] == p.project,
           f"{p.gateway}: compose project label {gw['project_label']!r} matches {p.project!r}, so compose replaces it instead of colliding on the name")
    consumers = {n: consumer_state(n) for n in p.consumers if consumer_state(n)}
    missing = [n for n in p.consumers if n not in consumers]
    j.set(gateway=gw, edge_was_running=running(p.edge), consumers=consumers)
    j.gate("preflight_consumers_recorded", not missing, f"raw-port clients recorded read-only: {sorted(consumers)}" + (f"; NOT FOUND: {missing}" if missing else ""))
    base = snapshot(p)
    j.set(preflight_snapshot=base)
    ok, detail = database_gate(base, p.schema)
    j.gate("preflight_database", ok, detail)
    if not a.skip_capability_probe:
        probe = ident(f"rollout_probe_{j.d['run_id'][-6:]}")
        try:
            psql(p, f'CREATE DATABASE "{probe}"', db="postgres")
            psql(p, f'ALTER DATABASE "{probe}" RENAME TO "{probe}_r"', db="postgres")
        finally:
            psql(p, f'DROP DATABASE IF EXISTS "{probe}"', db="postgres")
            psql(p, f'DROP DATABASE IF EXISTS "{probe}_r"', db="postgres")
        j.gate("preflight_rollback_capability", True, "the role can CREATE, RENAME and DROP a database: restore-and-swap rollback is available")
    config = compose_config(p)
    volume = next((v["source"] for v in config["services"]["backup"].get("volumes", []) if v.get("target") == "/backups"), None)
    j.gate("preflight_backup_volume", bool(config.get("volumes", {}).get(volume, {}).get("name")),
           f"backup service writes to volume {config.get('volumes', {}).get(volume, {}).get('name')}")
    old_dir = Path(a.old_compose_dir).resolve() if a.old_compose_dir else ROOT
    files = [old_dir / f for f in (a.old_compose_file or [])] or ([old_dir / "docker-compose.yml"] if p.production else list(p.compose_files))
    absent = [str(f) for f in files if not Path(f).is_file()]
    same = [Path(f).resolve() for f in files] == [Path(f).resolve() for f in p.compose_files]
    j.gate("preflight_old_compose", not absent, f"rollback compose files recorded with sha256: {[Path(f).name for f in files]}" + (" (rehearsal: old == new compose)" if same else ""))
    old = {"dir": str(old_dir), "project": p.project, "env_file": str(p.env_file), "files": [str(f) for f in files],
           "hashes": {str(f): hashlib.sha256(Path(f).read_bytes()).hexdigest() for f in files}}
    old_image = json.loads(run(old_argv(old) + ["config", "--format", "json"], env=p.extra_env, timeout=120).stdout)["services"][p.service].get("image")
    old_id = inspect(old_image, "{{.Id}}") if old_image else None
    shown = (old_image or "?").split("@")[0]
    if not old_image:
        why = "rollback compose defines no image for the gateway service"
    elif not old_id:
        why = f"rollback compose renders {shown}, which is not present locally: rollback could not start it, and nothing is ever pulled"
    elif old_id == target_id and same and not p.production:
        why = f"staging rehearsal: the rollback compose is the new compose and renders {shown}, the target image itself"
    elif old_id == target_id:
        why = f"rollback compose renders {shown}, the SAME image as the target (pass --old-compose-dir with the compose that runs the old gateway; only a staging rehearsal may reuse the new one)"
    else:
        why = f"rollback compose renders {shown}, present locally and not the target image"
    j.gate("preflight_old_image", old_stack_ok(old_id, target_id, same and not p.production), why)
    j.set(old_compose=old, phase="preflight")
    print(f"preflight complete for run {j.d['run_id']}; next: drain")


def cmd_status(p, j, a):
    print(json.dumps({k: j.d.get(k) for k in ("run_id", "target", "project", "phase", "opened_at", "backup_at", "preserved")}, indent=2, default=str))
    for event in j.d["events"][-40:]:
        print(f"{'PASS' if event['ok'] else 'FAIL'} {event['gate']}: {event['detail'][:120]}")
    print("gates not yet passed:", j.missing_gates(REQUIRED_GATES + (EDGE_GATES if p.edge else [])) or "none")


def cmd_run(p, j, a):
    for name, fn in (("drain", cmd_drain), ("flush", cmd_flush), ("backup", cmd_backup), ("migrate", cmd_migrate), ("validate", cmd_validate)):
        print(f"== {name}", flush=True)
        fn(p, j, a)
    if a.reopen:
        print("== reopen", flush=True)
        cmd_reopen(p, j, a)
    else:
        print("all gates passed while drained; traffic is still closed. Reopen with: reopen")


COMMANDS = {"preflight": cmd_preflight, "drain": cmd_drain, "flush": cmd_flush, "backup": cmd_backup, "migrate": cmd_migrate,
            "validate": cmd_validate, "reopen": cmd_reopen, "rollback": cmd_rollback, "status": cmd_status, "run": cmd_run}


def parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", choices=["stage", "prod"], default="stage")
    ap.add_argument("--allow-production", action="store_true", help="required together with --target prod")
    ap.add_argument("--project")
    ap.add_argument("--port", type=int)
    ap.add_argument("--edge-port", type=int)
    ap.add_argument("--env-file")
    ap.add_argument("--state-dir", default=str(ROOT / "ops/rollout/state"))
    ap.add_argument("--run")
    ap.add_argument("--new-run", action="store_true")
    ap.add_argument("--watch", action="append", default=[], help="extra container whose state must not change (inspect only)")
    ap.add_argument("--old-compose-dir")
    ap.add_argument("--old-compose-file", action="append")
    ap.add_argument("--skip-capability-probe", action="store_true")
    ap.add_argument("--grace", type=int, default=150, help="seconds docker waits for in-flight requests before SIGKILL")
    ap.add_argument("--settle", type=int, default=20, help="seconds the ledger must stay identical after the stop")
    ap.add_argument("--quiet-first", action="store_true")
    ap.add_argument("--quiet-for", type=int, help="seconds the ledger must stay idle before the old image is stopped "
                    "(default: proxy_batch_write_at from the profile's config + jitter + margin, 80 for 60)")
    ap.add_argument("--quiet-timeout", type=int, default=300)
    ap.add_argument("--accept-old-image-spend-risk", action="store_true")
    ap.add_argument("--accept-dropped-column", action="append", metavar="TABLE.COLUMN",
                    help="allow the migration to drop this column IF the live column holds no value; repeatable")
    ap.add_argument("--recover", choices=["forward", "old-stack"])
    ap.add_argument("--reopen", action="store_true")
    ap.add_argument("command", choices=sorted(COMMANDS))
    return ap


def main(argv=None):
    global ALLOW_PRODUCTION
    a = parser().parse_args(argv)
    ALLOW_PRODUCTION = bool(a.allow_production and a.target == "prod")
    try:
        if a.target == "prod" and not a.allow_production:
            raise GateError("refusing --target prod without --allow-production")
        p = make_profile(a)
        j = open_journal(a, p, create=a.command == "preflight")
        COMMANDS[a.command](p, j, a)
        return 0
    except GateError as exc:
        print(f"STOPPED: {redact(str(exc))}", file=sys.stderr)
        return 3 if "production" in str(exc) else 1
    except subprocess.TimeoutExpired as exc:
        print(f"STOPPED: timeout running {exc.cmd[:3]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
