"""Exercise the isolated mock provider over HTTP; no paid credentials are used."""
import importlib.util
import json
import subprocess
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def provider():
    path = ROOT / "ops/staging/mock_provider.py"
    assert path.exists(), "staging mock provider missing"
    spec = importlib.util.spec_from_file_location("mock_provider", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


def request(base, path, data=None):
    body = None if data is None else json.dumps(data).encode()
    with urllib.request.urlopen(urllib.request.Request(
        base + path, body, {"Content-Type": "application/json"}), timeout=5) as response:
        return json.load(response)


def test_mock_completion_returns_provider_usage_and_pii_fixture(provider):
    response = request(provider, "/v1/chat/completions", {"model": "test-model", "messages": []})
    assert response["choices"][0]["message"]["content"] == "Contact test.user@example.com"
    assert response["usage"] == {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12}


def test_mock_embeddings_preserve_requested_dimensions(provider):
    response = request(provider, "/v1/embeddings", {"model": "local-embed", "input": ["a", "b"], "dimensions": 1024})
    assert len(response["data"]) == 2
    assert len(response["data"][0]["embedding"]) == 1024
    assert response["data"][0]["embedding"] == response["data"][1]["embedding"]


def test_staging_compose_has_private_independent_data_and_no_production_secrets():
    result = subprocess.run([
        "docker", "compose", "--env-file", str(ROOT / "ops/staging/staging.env"),
        "-f", str(ROOT / "compose.staging.yaml"), "-p", "gateway-upgrade-test", "config", "--format", "json",
    ], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    assert all(not network.get("external") for network in config["networks"].values())
    assert config["networks"]["default"]["internal"] is True
    assert not config["networks"]["edge"].get("internal", False)
    assert set(config["services"]["litellm"]["networks"]) == {"default", "edge"}
    assert all(set(service["networks"]) == {"default"} for name, service in config["services"].items() if name != "litellm")
    for service in config["services"].values():
        assert "container_name" not in service
        assert "env_file" not in service
        assert "extra_hosts" not in service
        for port in service.get("ports", []):
            assert port["host_ip"] == "127.0.0.1"
            assert str(port["published"]) not in {"4000", "5432", "6379", "5001", "5002"}
    assert not config["services"]["postgres"].get("ports")
    assert not config["services"]["redis"].get("ports")
    assert all(not volume.get("external") for volume in config["volumes"].values())
    assert config["services"]["litellm"]["environment"]["DATABASE_URL"].startswith("postgresql://staging:")
