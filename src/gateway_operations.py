"""Fail closed deployment gates; no migrations or provider calls."""
import os

VERIFIED_DIGEST = "sha256:2e4c0371f3a8c28e4da131d77abaa8341cd3b0c2fcc4d34d7c5900431af7b9d0"
VERIFIED_IMAGES = {f"{registry}/berriai/litellm@{VERIFIED_DIGEST}"
                   for registry in ("ghcr.io", "ghcr.nju.edu.cn")}


def validate_image(image):
    if image not in VERIFIED_IMAGES:
        raise ValueError("LITELLM_IMAGE must name the verified 1.106.0 digest and registry")


def startup_preflight():
    import yaml
    from provider_policy import resolved_pricing, register_verified_models
    validate_image(os.environ.get("LITELLM_IMAGE"))
    if os.environ.get("DISABLE_SCHEMA_UPDATE") != "true":
        raise ValueError("Schema changes require the explicit migration procedure")
    register_verified_models()
    with open(os.environ["CONFIG_FILE_PATH"], encoding="utf-8") as file:
        config = yaml.safe_load(file)
    for deployment in config["model_list"]:
        params = deployment["litellm_params"]
        if params["model"] == "auto_router/complexity_router" or "*" in params["model"]:
            continue  # Runtime deployment hook validates the resolved wildcard.
        resolved_pricing(params, deployment.get("model_info"))


if __name__ == "__main__":
    startup_preflight()
    print("Verified image and resolved static pricing gates passed; wildcards gated at dispatch.")
