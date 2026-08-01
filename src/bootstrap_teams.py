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

Keys are create-only on purpose. LiteLLM returns the plaintext once, at creation,
and stores only a hash — there is nothing to reconcile afterwards. An existing
key_alias is reported and left untouched. To rotate: POST /key/delete (or use the
Admin UI), then re-run.

Only stdlib plus pyyaml, so it runs anywhere the gateway does.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
TEAMS_FILE = REPO_ROOT / "src" / "teams.yaml"
KEY_DIR = REPO_ROOT / "secrets" / "keys"

TEAM_FIELDS = ("max_budget", "budget_duration", "rpm_limit", "tpm_limit")
KEY_FIELDS = ("rpm_limit", "tpm_limit", "max_budget", "budget_duration", "duration")


class GatewayError(RuntimeError):
    pass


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


def resolve_models(spec_aliases, catalogue: list[str], never_grant: set[str]) -> tuple[list[str], list[str]]:
    """Expand a team's `aliases` into an allowlist. Returns (models, warnings)."""
    if spec_aliases in (None, "*", ["*"]):
        return catalogue, []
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
        if want is not None and existing.get(field) != want:
            changes[field] = want
    if sorted(existing.get("models") or []) != models:
        changes["models"] = models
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
    teams = spec.get("teams") or []
    if not teams:
        print(f"No teams declared in {args.file}.", file=sys.stderr)
        return 2

    catalogue = available_groups(base, master, never_grant)
    print(f"gateway {base}")
    print(f"callable groups: {', '.join(catalogue) or '(none)'}")
    if never_grant:
        print(f"never granted:   {', '.join(sorted(never_grant))}")
    print()

    live = {
        t.get("team_alias"): t
        for t in _rows(call(base, master, "/team/list"), "teams", "data")
        if isinstance(t, dict)
    }
    planned = applied = 0

    for team in teams:
        alias = team.get("team_alias")
        if not alias:
            print("skipping a team with no team_alias", file=sys.stderr)
            continue

        models, warnings = resolve_models(team.get("aliases"), catalogue, never_grant)
        for w in warnings:
            print(f"  WARNING [{alias}] {w}", file=sys.stderr)

        existing = live.get(alias)
        if existing is None:
            print(f"CREATE team {alias}")
            print(f"   models: {', '.join(models)}")
            for f in TEAM_FIELDS:
                if team.get(f) is not None:
                    print(f"   {f}: {team[f]}")
            planned += 1
            if not args.dry_run:
                payload = {"team_alias": alias, "models": models}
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

        known = {
            k.get("key_alias")
            for k in _rows(call(base, master, f"/key/list?team_id={team_id}"), "keys", "data")
            if isinstance(k, dict)
        }
        for key_spec in team.get("keys") or []:
            key_alias = key_spec.get("key_alias")
            if not key_alias:
                print(f"  skipping a key of {alias} with no key_alias", file=sys.stderr)
                continue
            if key_alias in known:
                print(f"OK     key  {key_alias} exists (create-only; delete it to rotate)")
                continue
            print(f"CREATE key  {key_alias}")
            planned += 1
            if args.dry_run:
                continue
            payload = {"team_id": team_id, "key_alias": key_alias}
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
