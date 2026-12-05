"""Opt-in real API bootstrap checks against only the isolated staging port.

Run STAGING_BOOTSTRAP_TEST=1 with gateway-upgrade-stage healthy on port 4400.
The fixed URL and public staging credential prevent accidental production writes.
No inference requests are made.
"""
import hashlib
import os
import sys
from uuid import uuid4

import pytest
import yaml

import bootstrap_teams as bootstrap

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_BOOTSTRAP_TEST") != "1",
    reason="Native staging API gate pending: explicitly opt in after the isolated target image boots")
BASE = "http://127.0.0.1:4400"
MASTER = "sk-test-staging-local-only-do-not-use-in-production"


def test_staged_bootstrap_repeat_pagination_and_restricted_key(tmp_path, monkeypatch):
    prefix = f"bootstrap-{uuid4().hex[:12]}"
    created_keys = []
    team_id = None
    try:
        team = bootstrap.call(BASE, MASTER, "/team/new", {
            "team_alias": prefix, "models": ["worker", "embed.default"],
            "metadata": {"owner": "staged-test", "guardrail_policy": "standard", "cache_mode": "exact"}})
        team_id = team["team_id"]
        rag_alias = f"{prefix}-rag-dev-embed"
        rag = bootstrap.call(BASE, MASTER, "/key/generate", {
            "key_alias": rag_alias, "models": ["embed.default"], "rpm_limit": 7,
            "tpm_limit": 800, "max_budget": 2, "duration": "90d"})
        created_keys.append(rag["key"])
        rag_hash = hashlib.sha256(rag["key"].encode()).hexdigest()
        before = bootstrap.call(BASE, MASTER, "/key/info?key=" + rag_hash)["info"]
        # Native key/list defaults to newest first. Seed more than bootstrap's
        # actual page size AFTER the restricted key so it must be on a later page.
        for index in range(101):
            key = bootstrap.call(BASE, MASTER, "/key/generate", {"key_alias": f"{prefix}-other-{index}", "team_id": team_id})
            created_keys.append(key["key"])
        first_page = bootstrap.call(BASE, MASTER, "/key/list?page=1&size=100&return_full_object=true")
        assert len(first_page["keys"]) == 100
        assert first_page["total_count"] >= 102 and first_page["total_pages"] > 1
        assert rag_alias not in {key.get("key_alias") for key in first_page["keys"]}
        later_aliases = set()
        for page in range(2, first_page["total_pages"] + 1):
            reply = bootstrap.call(BASE, MASTER, f"/key/list?page={page}&size=100&return_full_object=true")
            later_aliases.update(key.get("key_alias") for key in reply["keys"])
        assert rag_alias in later_aliases, "fixture must exercise bootstrap's later-page lookup"

        manifest = tmp_path / "teams.yaml"
        manifest.write_text(yaml.safe_dump({"teams": [{"team_alias": prefix,
            "aliases": ["worker", "embed.default"], "guardrail_policy": "strict", "cache_mode": "exact",
            "keys": [{"key_alias": rag_alias, "aliases": ["embed.default"], "reconcile_existing": True,
                      "rpm_limit": 99, "duration": "1d"}]}]}))
        monkeypatch.setenv("GATEWAY_URL", BASE)
        monkeypatch.setenv("LITELLM_MASTER_KEY", MASTER)
        monkeypatch.setattr(sys, "argv", ["bootstrap_teams", "--file", str(manifest)])
        monkeypatch.setattr(bootstrap, "KEY_DIR", tmp_path / "keys")
        assert bootstrap.main() == 0
        after_first = bootstrap.call(BASE, MASTER, "/key/info?key=" + rag_hash)["info"]
        count_first = bootstrap.call(BASE, MASTER, "/key/list?size=100&return_full_object=true")["total_count"]
        assert bootstrap.main() == 0
        after_second = bootstrap.call(BASE, MASTER, "/key/info?key=" + rag_hash)["info"]
        assert bootstrap.call(BASE, MASTER, "/key/list?size=100&return_full_object=true")["total_count"] == count_first
        assert after_first["team_id"] == team_id
        assert after_first["models"] == ["embed.default"]
        for field in ("expires", "rpm_limit", "tpm_limit", "max_budget", "spend"):
            assert after_first[field] == before[field]
            assert after_second[field] == before[field]
        updated = bootstrap.call(BASE, MASTER, "/team/info?team_id=" + team_id)["team_info"]
        assert updated["metadata"] == {"owner": "staged-test", "guardrail_policy": "strict", "cache_mode": "exact"}
        assert not (tmp_path / "keys").exists(), "existing keys must not be regenerated"
    finally:
        for offset in range(0, len(created_keys), 100):
            bootstrap.call(BASE, MASTER, "/key/delete", {"keys": created_keys[offset:offset + 100]})
        if team_id:
            bootstrap.call(BASE, MASTER, "/team/delete", {"team_ids": [team_id]})
