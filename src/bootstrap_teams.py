"""Apply src/teams.yaml to a running LiteLLM gateway. Idempotent.

    uv run --with pyyaml python src/bootstrap_teams.py --dry-run
    uv run --with pyyaml python src/bootstrap_teams.py

Env:
    LITELLM_MASTER_KEY   required
    GATEWAY_URL          default http://localhost:4000

Replaces the hand-pasted curl calls in README. Two things it removes:

1. The `models` allowlist footgun. A team may only call the groups listed in
   `models`. Miss one and the request is rejected by auth, which reads like the
   provider failing. The allowlist is derived from the gateway's own /v1/models,
   so it cannot drift from src/config.yaml.
2. No record of who has what outside the database.

Existing keys retain their limits and expiry. An explicit reconcile_existing
entry can attach an existing key to its team and narrow its model permissions;
it never rotates a key or broadens an existing allowlist.

Only stdlib plus pyyaml, so it runs anywhere the gateway does.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from urllib.parse import urlencode
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
TEAMS_FILE = REPO_ROOT / "src" / "teams.yaml"
KEY_DIR = REPO_ROOT / "secrets" / "keys"

TEAM_FIELDS = ("max_budget", "budget_duration", "rpm_limit", "tpm_limit", "model_max_budget")
# allowed_routes is what makes a read-only key read-only: a key restricted to /spend/logs cannot reach /v1/*
# whatever models it inherits from its team.
KEY_FIELDS = ("rpm_limit", "tpm_limit", "max_budget", "budget_duration", "duration", "allowed_routes",
              "model_max_budget")
POLICY_VALUES = {"guardrail_policy": ("standard", "strict"), "cache_mode": ("exact", "semantic")}


class GatewayError(RuntimeError):
    pass


def declared_budgets(value) -> dict:
    """`model_max_budget` reduced to the members teams.yaml actually declares.

    LiteLLM stores it as a BudgetConfig and echoes the whole object back, with every member it was not given
    set to null. Comparing that to the spec reports drift on every run, so the team is rewritten each time and
    the script stops being idempotent."""
    return {model: {k: v for k, v in (config or {}).items() if v is not None}
            for model, config in (value or {}).items()}


def check_model_budgets(spec: dict, models: list[str], what: str) -> None:
    """A per-model budget on a model the allowlist does not carry is never charged against anything.

    Nothing rejects it: the budget sits in the database, no request can ever match it, and `/team/info` shows
    it as configured. A typo in a model name is therefore an unlimited team that reads like a capped one."""
    unknown = sorted(set(declared_budgets(spec.get("model_max_budget"))) - set(models))
    if unknown:
        raise GatewayError(f"{what}: model_max_budget names {', '.join(unknown)}, which it is not allowed to call")


def call(base: str, key: str, path: str, payload: dict | None = None) -> dict:
    """GET when payload is None, otherwise POST JSON."""
    url = f"{base.rstrip('/')}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method="POST" if data else "GET",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode() or "{}"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise GatewayError(f"{exc.code} on {path}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise GatewayError(f"cannot reach {url}: {exc.reason}. Is the gateway up?") from exc
    try:
        return json.loads(body)
    except ValueError as exc:
        raise GatewayError(f"non-JSON reply from {path}: {body[:200]!r}") from exc


def _rows(reply, *keys: str) -> list:
    """LiteLLM wraps collections inconsistently across versions."""
    if isinstance(reply, list):
        return reply
    for k in keys:
        value = reply.get(k)
        if isinstance(value, list):
            return value
    return []


def is_business_alias(name: str) -> bool:
    """True only for a bare alias like "worker" or "embedding".

    /v1/models does not just list the declared groups: a wildcard group such as
    openrouter/* is EXPANDED into that provider's whole catalogue, so the reply
    contains concrete ids like openrouter/anthropic/claude-opus-4.5. Filtering on
    a literal "*" was not enough -- it let 109 models through, most of them paid,
    turning `aliases: ["*"]` into a grant of every model on OpenRouter.

    Spend on those IS tracked: /model/info shows model_info.input_cost_per_token
    resolved from LiteLLM's built-in cost map (5e-06 for claude-opus-4.5), so
    max_budget still applies. This is an over-grant of access, not an uncapped
    spend hole. It still matters -- least privilege, and a passthrough has no
    load balancing or fallback -- so anything provider-prefixed must be granted
    by hand in teams.yaml.
    """
    return "/" not in name and "*" not in name


def available_groups(base: str, key: str, never_grant: set[str]) -> list[str]:
    """Bare alias groups that may be auto-granted, minus never_grant."""
    reply = call(base, key, "/v1/models")
    names = [m.get("id") for m in _rows(reply, "data") if isinstance(m, dict) and m.get("id")]
    return sorted(n for n in names if n not in never_grant and is_business_alias(n))


def resolve_models(spec_aliases, catalogue: list[str], never_grant: set[str],
                   wildcard_excludes: set[str] = frozenset()) -> tuple[list[str], list[str]]:
    """Expand a team's `aliases` into an allowlist. Returns (models, warnings).

    `never_grant` is absolute: no team may call those, however they are named. `wildcard_excludes` is narrower and
    is the one an alias belonging to a single client wants -- "*" does not pick it up, but a team that names it gets
    it. Putting such an alias in never_grant instead silently grants the naming team nothing, which looks from the
    client side like a gateway that serves no models at all."""
    if spec_aliases in (None, "*", ["*"]):
        return [alias for alias in catalogue if alias not in wildcard_excludes], []
    warnings = []
    models, blocked = [], []
    for alias in spec_aliases:
        if alias in never_grant:
            blocked.append(alias)
            continue
        if not is_business_alias(alias):
            # Explicit provider-prefixed grant. Allowed, but say so out loud: these
            # bypass the alias indirection and have no pricing attached.
            warnings.append(
                f"{alias!r} is a provider-prefixed passthrough — no load balancing and "
                f"no fallback. Spend is still tracked from LiteLLM's built-in cost map."
            )
        elif alias not in catalogue:
            warnings.append(f"alias {alias!r} is not exposed by the gateway — typo, or config.yaml not reloaded?")
        models.append(alias)
    if blocked:
        warnings.append(f"refused by never_grant: {', '.join(blocked)}")
    return sorted(set(models)), warnings


def team_drift(existing: dict, spec: dict, models: list[str]) -> dict:
    """Fields whose live value differs from teams.yaml."""
    changes = {}
    for field in TEAM_FIELDS:
        want = spec.get(field)
        if want is None:
            continue
        live = existing.get(field)
        if field == "model_max_budget":
            live, want_cmp = declared_budgets(live), declared_budgets(want)
        else:
            want_cmp = want
        if live != want_cmp:
            changes[field] = want
    if sorted(existing.get("models") or []) != models:
        changes["models"] = models
    metadata = dict(existing.get("metadata") or {})
    metadata.update(team_policy(spec))
    if metadata != (existing.get("metadata") or {}):
        changes["metadata"] = metadata
    return changes


def team_policy(spec: dict) -> dict:
    policy = {field: spec.get(field, choices[0]) for field, choices in POLICY_VALUES.items()}
    for field, value in policy.items():
        if value not in POLICY_VALUES[field]:
            raise ValueError(f"{field} must be one of {', '.join(POLICY_VALUES[field])}")
    return policy


def existing_keys(base: str, master: str) -> dict[str, dict]:
    """Read every full key object, including keys that have no team yet."""
    keys = {}
    page = 1
    while True:
        query = urlencode({"page": page, "size": 100, "return_full_object": "true"})
        reply = call(base, master, f"/key/list?{query}")
        rows = _rows(reply, "keys", "data")
        for row in rows:
            if not isinstance(row, dict):
                raise GatewayError("/key/list did not return full key objects")
            alias = row.get("key_alias")
            if alias:
                if alias in keys and keys[alias].get("token") != row.get("token"):
                    raise GatewayError(f"ambiguous existing key_alias {alias!r}; refusing to reconcile")
                keys[alias] = row
        total_pages = reply.get("total_pages") if isinstance(reply, dict) else None
        if total_pages is not None:
            if page >= int(total_pages):
                break
        elif len(rows) < 100:
            break
        if not rows:
            raise GatewayError("/key/list pagination ended before its reported total_pages")
        page += 1
    return keys


def key_reconciliation(existing: dict, team_id: str, models: list[str] | None) -> dict:
    """Only ownership and narrower permissions may change; never reset spend/expiry."""
    changes = {}
    if existing.get("team_id") != team_id:
        changes["team_id"] = team_id
    if models is not None:
        current = existing.get("models") or []
        narrowed = sorted(set(models) & set(current)) if current else models
        if not narrowed:
            raise GatewayError("existing key has no permitted models in the requested allowlist")
        if sorted(current) != narrowed:
            changes["models"] = narrowed
    return changes


def main() -> int:
    ap = argparse.ArgumentParser(description="Apply src/teams.yaml to the gateway")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    ap.add_argument("--file", default=str(TEAMS_FILE), help=f"default: {TEAMS_FILE}")
    args = ap.parse_args()

    master = os.environ.get("LITELLM_MASTER_KEY")
    if not master:
        print("LITELLM_MASTER_KEY is not set.", file=sys.stderr)
        return 2
    base = os.environ.get("GATEWAY_URL", "http://localhost:4000").removesuffix("/v1")

    spec = yaml.safe_load(Path(args.file).read_text(encoding="utf-8")) or {}
    never_grant = set(spec.get("never_grant") or [])
    wildcard_excludes = set(spec.get("wildcard_excludes") or [])
    teams = spec.get("teams") or []
    if not teams:
        print(f"No teams declared in {args.file}.", file=sys.stderr)
        return 2
    try:
        for team in teams:
            team_policy(team)
    except ValueError as exc:
        print(f"Invalid team policy: {exc}", file=sys.stderr)
        return 2

    catalogue = available_groups(base, master, never_grant)
    print(f"gateway {base}")
    print(f"callable groups: {', '.join(catalogue) or '(none)'}")
    if never_grant:
        print(f"never granted:   {', '.join(sorted(never_grant))}")
    if wildcard_excludes:
        print(f'not in "*":      {", ".join(sorted(wildcard_excludes))}')
    print()

    live = {
        t.get("team_alias"): t
        for t in _rows(call(base, master, "/team/list"), "teams", "data")
        if isinstance(t, dict)
    }
    known = existing_keys(base, master)
    planned = applied = 0

    for team in teams:
        alias = team.get("team_alias")
        if not alias:
            print("skipping a team with no team_alias", file=sys.stderr)
            continue

        models, warnings = resolve_models(team.get("aliases"), catalogue, never_grant, wildcard_excludes)
        for w in warnings:
            print(f"  WARNING [{alias}] {w}", file=sys.stderr)
        check_model_budgets(team, models, f"team {alias!r}")
        for key_spec in team.get("keys") or []:
            # Against the team's allowlist here, so a mistyped model name writes nothing at all. The key's own
            # narrower list is checked again below, once it has been resolved.
            check_model_budgets(key_spec, models, f"key {key_spec.get('key_alias')!r}")

        existing = live.get(alias)
        if existing is None:
            print(f"CREATE team {alias}")
            print(f"   models: {', '.join(models)}")
            for f in TEAM_FIELDS:
                if team.get(f) is not None:
                    print(f"   {f}: {team[f]}")
            planned += 1
            if not args.dry_run:
                payload = {"team_alias": alias, "models": models, "metadata": team_policy(team)}
                payload.update({f: team[f] for f in TEAM_FIELDS if team.get(f) is not None})
                existing = call(base, master, "/team/new", payload)
                applied += 1
        else:
            changes = team_drift(existing, team, models)
            if changes:
                print(f"UPDATE team {alias} ({existing.get('team_id')})")
                for f, v in changes.items():
                    print(f"   {f}: {existing.get(f)!r} -> {v!r}")
                planned += 1
                if not args.dry_run:
                    call(base, master, "/team/update", {"team_id": existing["team_id"], **changes})
                    applied += 1
            else:
                print(f"OK     team {alias} matches teams.yaml")

        team_id = (existing or {}).get("team_id")
        if not team_id:
            if args.dry_run:
                print("   (keys deferred: team does not exist yet)")
            continue

        for key_spec in team.get("keys") or []:
            key_alias = key_spec.get("key_alias")
            if not key_alias:
                print(f"  skipping a key of {alias} with no key_alias", file=sys.stderr)
                continue
            key_models = None
            if "aliases" in key_spec:
                key_models, key_warnings = resolve_models(key_spec["aliases"], catalogue, never_grant, wildcard_excludes)
                if key_warnings or not key_models or not set(key_models) <= set(models):
                    raise GatewayError(f"key {key_alias!r} must specify permitted team aliases")
            check_model_budgets(key_spec, key_models or models, f"key {key_alias!r}")
            if key_alias in known:
                current = known[key_alias]
                if key_spec.get("reconcile_existing"):
                    changes = key_reconciliation(current, team_id, key_models)
                    if changes:
                        print(f"UPDATE key  {key_alias} (team/allowlist only; limits and expiry retained)")
                        planned += 1
                        if not args.dry_run:
                            token = current.get("token") or current.get("key")
                            if not token:
                                raise GatewayError(f"no identifier for existing key {key_alias!r}")
                            call(base, master, "/key/update", {"key": token, **changes})
                            current.update(changes)
                            applied += 1
                        continue
                elif current.get("team_id") not in (None, team_id):
                    raise GatewayError(f"key {key_alias!r} belongs to another team; reconciliation is not enabled")
                print(f"OK     key  {key_alias} exists (limits and expiry retained)")
                continue
            print(f"CREATE key  {key_alias}")
            planned += 1
            if args.dry_run:
                continue
            payload = {"team_id": team_id, "key_alias": key_alias}
            if key_models is not None:
                payload["models"] = key_models
            payload.update({f: key_spec[f] for f in KEY_FIELDS if key_spec.get(f) is not None})
            reply = call(base, master, "/key/generate", payload)
            secret = reply.get("key")
            if not secret:
                print(f"  ERROR no key in /key/generate reply for {key_alias}", file=sys.stderr)
                continue
            KEY_DIR.mkdir(parents=True, exist_ok=True)
            out = KEY_DIR / f"{alias}__{key_alias}.key"
            out.write_text(secret + "\n", encoding="utf-8")
            # Deliberately prints the path, never the value.
            print(f"   written to {out.relative_to(REPO_ROOT)} (gitignored)")
            known[key_alias] = {**payload, "token": reply.get("token") or secret}
            applied += 1

    print()
    if args.dry_run:
        print(f"dry run: {planned} change(s) would be applied. Re-run without --dry-run.")
    else:
        print(f"{applied} of {planned} change(s) applied.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GatewayError as exc:
        print(f"gateway error: {exc}", file=sys.stderr)
        sys.exit(1)
