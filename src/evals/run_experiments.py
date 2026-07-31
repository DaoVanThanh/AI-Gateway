"""Per-alias eval experiments via LangSmith (Phase 8).

LiteLLM has no provider-agnostic native evals, so quality gating lives here:
before promoting a model change into an alias's primary deployment, run the
candidate group against that alias's golden dataset and compare experiments
side-by-side in the LangSmith UI.

Datasets: build them in LangSmith from production traces (project
llm-gateway-prod -> filter by model group -> add to dataset). Expected schema:
    inputs:  {"messages": [{"role": "user", "content": "..."}]}
    outputs: {"answer": "<reference answer, optional>"}

Usage:
    pip install langsmith openai
    export LANGSMITH_API_KEY=...            # workspace with the datasets
    export GATEWAY_URL=http://localhost:4000/v1
    export GATEWAY_KEY=sk-...               # virtual key allowed to call the groups
    # add a temporary candidate group (e.g. supervisor-candidate) in src/config.yaml, then:
    python src/evals/run_experiments.py --alias supervisor --candidate supervisor-candidate
    # baseline run of the current group for comparison:
    python src/evals/run_experiments.py --alias supervisor --candidate supervisor

Promotion rule: a candidate replaces the primary deployment only after a green
experiment on the alias's golden dataset.
"""

import argparse
import json
import os

from langsmith import Client, evaluate
from openai import OpenAI

JUDGE_ALIAS = os.environ.get("JUDGE_ALIAS", "worker")

client = OpenAI(
    base_url=os.environ.get("GATEWAY_URL", "http://localhost:4000/v1"),
    api_key=os.environ["GATEWAY_KEY"],
)


def make_target(model_group: str):
    def target(inputs: dict) -> dict:
        resp = client.chat.completions.create(
            model=model_group,
            messages=inputs["messages"],
        )
        return {"answer": resp.choices[0].message.content or ""}

    return target


def judge_correctness(inputs: dict, outputs: dict, reference_outputs: dict) -> dict:
    """LLM-as-judge scored by the gateway itself (JUDGE_ALIAS group)."""
    question = json.dumps(inputs["messages"], ensure_ascii=False)
    reference = (reference_outputs or {}).get("answer", "")
    candidate = outputs.get("answer", "")
    prompt = (
        "You are a strict evaluator. Score the CANDIDATE answer for the given "
        "conversation on correctness and helpfulness.\n"
        f"CONVERSATION: {question}\n"
        + (f"REFERENCE ANSWER: {reference}\n" if reference else "")
        + f"CANDIDATE ANSWER: {candidate}\n"
        'Reply with JSON only: {"score": <0.0-1.0>, "reason": "<one sentence>"}'
    )
    resp = client.chat.completions.create(
        model=JUDGE_ALIAS,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.0,
        response_format={"type": "json_object"},
    )
    try:
        verdict = json.loads(resp.choices[0].message.content or "{}")
        score = float(verdict.get("score", 0.0))
        reason = str(verdict.get("reason", ""))
    except (ValueError, TypeError):
        score, reason = 0.0, "judge returned unparseable output"
    return {"key": "correctness", "score": score, "comment": reason}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--alias", required=True, help="alias under evaluation (dataset owner), e.g. supervisor")
    ap.add_argument("--candidate", required=True, help="model group to call, e.g. supervisor-candidate")
    ap.add_argument("--dataset", default=None, help="LangSmith dataset name (default: <alias>-golden)")
    ap.add_argument("--max-concurrency", type=int, default=2, help="keep low: free-tier provider rpm")
    args = ap.parse_args()

    dataset = args.dataset or f"{args.alias}-golden"
    Client().read_dataset(dataset_name=dataset)  # fail fast if missing

    result = evaluate(
        make_target(args.candidate),
        data=dataset,
        evaluators=[judge_correctness],
        experiment_prefix=f"{args.alias}::{args.candidate}",
        max_concurrency=args.max_concurrency,
        metadata={"alias": args.alias, "candidate_group": args.candidate, "judge": JUDGE_ALIAS},
    )
    print(f"\nExperiment: {result.experiment_name}")
    print("Compare runs in LangSmith: Datasets & Experiments ->", dataset)


if __name__ == "__main__":
    main()
