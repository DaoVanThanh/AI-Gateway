"""Opt-in native DB/auth/Presidio proof against the isolated mock-only fixture."""
import os
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.skipif(os.environ.get("STAGING_GUARDRAILS_TEST") != "1",
    reason="Opt in only after isolated native fixture startup; official image gate remains separate")
BASE = "http://127.0.0.1:4400"
MASTER = "sk-staging-local-only-do-not-use-in-production"


def test_real_key_team_policy_presidio_local_vectors_and_override_admission():
    team_id, keys = None, []
    with httpx.Client(base_url=BASE, timeout=60) as client:
        def admin(path, payload):
            response = client.post(path, json=payload, headers={"Authorization": f"Bearer {MASTER}"})
            assert response.status_code == 200, f"staging admin request failed ({response.status_code})"
            return response.json()
        try:
            team = admin("/team/new", {"team_alias": f"guardrail-{uuid4().hex[:12]}",
                "models": ["worker", "embed.default"], "metadata": {"guardrail_policy": "strict", "cache_mode": "exact"}})
            team_id = team["team_id"]
            key = admin("/key/generate", {"team_id": team_id})["key"]
            keys.append(key)
            headers = {"Authorization": f"Bearer {key}"}
            payload = {"model": "worker", "user": "test.user@example.com",
                       "messages": [{"role": "user", "content": "Hello test.user@example.com"}]}
            response = client.post("/v1/chat/completions", json=payload, headers=headers)
            assert response.status_code == 200, f"staging inference rejected ({response.status_code}): {response.text}"
            text = response.json()["choices"][0]["message"]["content"]
            assert "example.com" not in text and "EMAIL_ADDRESS" in text
            for override in ({"guardrails": []}, {"metadata": {"guardrail_policy": "standard"}},
                             {"api_base": "http://fixture.invalid"}, {"extra_body": {"model": "other"}}):
                result = client.post("/v1/chat/completions", json={**payload, **override}, headers=headers)
                assert result.status_code == 400
            result = client.post("/v1/chat/completions", json={"model": "worker", "messages": [
                {"role": "user", "content": "My card is 4111111111111111"}]}, headers=headers)
            assert result.status_code == 400
            result = client.post("/v1/embeddings", json={"model": "embed.default", "input": ["test.user@example.com"], "dimensions": 1024}, headers=headers)
            assert result.status_code == 200
            assert result.json()["data"][0]["embedding"] == [0.125] * 1024
            restricted = admin("/key/generate", {"team_id": team_id, "models": ["embed.default"]})["key"]
            keys.append(restricted)
            result = client.post("/v1/chat/completions", json=payload, headers={"Authorization": f"Bearer {restricted}"})
            assert result.status_code in (401, 403)
            assert client.post("/v1/chat/completions", json=payload).status_code in (401, 403)
        finally:
            if keys:
                admin("/key/delete", {"keys": keys})
            if team_id:
                admin("/team/delete", {"team_ids": [team_id]})


# The only non-ASCII literal in the suite, and it has to be: while PERSON was configured the staged
# analyzer answered this sentence with PERSON "bien do" 0.85 and PERSON "do va do" 0.85.
VIETNAMESE = "Cảm biến độ ẩm KESTREL 3000"


def test_vietnamese_text_survives_while_structured_entities_are_still_masked():
    """PERSON was dropped from `pii_entities_config` on 2026-10-24 by the owner's decision. The analyzer ships the
    English spaCy model, which cannot tell a Vietnamese noun phrase from a name, so masking rewrote ordinary text.
    Every remaining entity is regex with context words, so the structured half of the control is unaffected."""
    team_id, keys = None, []
    with httpx.Client(base_url=BASE, timeout=60) as client:
        def admin(path, payload):
            response = client.post(path, json=payload, headers={"Authorization": f"Bearer {MASTER}"})
            assert response.status_code == 200, f"staging admin request failed ({response.status_code})"
            return response.json()
        try:
            team = admin("/team/new", {"team_alias": f"vn-{uuid4().hex[:12]}", "models": ["worker"],
                                       "metadata": {"guardrail_policy": "standard", "cache_mode": "off"}})
            team_id = team["team_id"]
            key = admin("/key/generate", {"team_id": team_id})["key"]
            keys.append(key)
            # fixture-echo makes the mock answer with the messages it received, so this reads what the scan
            # actually sent upstream rather than what the gateway chose to show the client.
            response = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                json={"model": "worker", "messages": [{"role": "user",
                      "content": f"{VIETNAMESE}, fixture-echo, lien he an.nguyen@example.com"}]})
            assert response.status_code == 200, f"staging inference rejected ({response.status_code}): {response.text}"
            received = response.json()["choices"][0]["message"]["content"]
            assert VIETNAMESE in received, f"the scan rewrote ordinary Vietnamese text: {received!r}"
            assert "PERSON" not in received
            assert "EMAIL_ADDRESS" in received and "an.nguyen@example.com" not in received
        finally:
            if keys:
                admin("/key/delete", {"keys": keys})
            if team_id:
                admin("/team/delete", {"team_ids": [team_id]})
