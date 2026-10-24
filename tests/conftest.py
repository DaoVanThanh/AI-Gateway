"""All default tests use bundled model metadata and local fixtures."""
import os
import importlib.util

import pytest

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
os.environ["LITELLM_LOG"] = "ERROR"


@pytest.fixture
def native_litellm():
    if importlib.util.find_spec("litellm") is None:
        pytest.skip(
            "Native LiteLLM tests pending: install requirements-dev.txt; foundation dependency "
            "download was interrupted after a bounded attempt, and target image retrieval failed TLS"
        )
