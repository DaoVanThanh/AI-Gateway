"""Per-alias eval experiments via LangSmith (Phase 8).

Quality gating lives here, not in the gateway: before promoting a model change
into an alias's primary deployment, run the candidate group against that alias's
golden dataset and compare experiments side-by-side in the LangSmith UI.

Newer LiteLLM builds do expose an OpenAI-shaped /evals API. It does not replace
this script — the golden datasets are built from our own production traces and
the promotion gate has to live in git. Check whether the pinned build has it:
    curl -s $BASE/evals -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
      -o /dev/null -w '%{http_code}\n'      # 404 => not on this version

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
    # grade with a different group than JUDGE_ALIAS (default worker):
    python src/evals/run_experiments.py --alias supervisor --candidate supervisor --judge-alias summarizer

A judge that cannot produce JSON is reported as a JUDGE ERROR on stderr and left
unscored. It is never scored 0.0 — that used to make every row look like a bad
candidate answer when `drop_params: true` stripped response_format.

Promotion rule: a candidate replaces the primary deployment only after a green
experiment on the alias's golden dataset.
"""

import argparse
import json
import os
import re
import sys

from langsmith import Client, evaluate
from openai import OpenAI

DEFAULT_JUDGE_ALIAS = os.environ.get("JUDGE_ALIAS", "worker")
_JSON_OBJ = re.compile(r"\{.*\}", re.DOTALL)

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


def _extract_verdict(raw: str | None) -> dict | None:
    """Pull the judge's JSON object out of whatever it actually replied with.

    `drop_params: true` in src/config.yaml means `response_format` is silently
    dropped for providers that don't support it, so the judge may answer with
    prose or a ```json fence. Returns None when nothing usable is found — the
    caller must NOT turn that into 0.0, which would be indistinguishable from a
    genuinely bad candidate answer.
    """
    if not raw:
        return None
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    match = _JSON_OBJ.search(text)
    for candidate in (text, match.group(0) if match else None):
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def make_judge(judge_alias: str):
    """Build the LLM-as-judge evaluator, scored by the gateway itself."""
    failures = {"count": 0}

    def judge_correctness(inputs: dict, outputs: dict, reference_outputs: dict) -> dict:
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
            model=judge_alias,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.0,
            # Best effort: may be dropped by the gateway, hence _extract_verdict.
            response_format={"type": "json_object"},
        )
        raw = resp.choices[0].message.content
        verdict = _extract_verdict(raw)

        if verdict is None or "score" not in verdict:
            failures["count"] += 1
            print(
                f"JUDGE ERROR #{failures['count']}: alias {judge_alias!r} returned no "
                f"usable JSON score. Reporting an eval error instead of 0.0, which "
                f"would look like a bad candidate answer.\n"
                f"  raw[:200]={(raw or '')[:200]!r}",
                file=sys.stderr,
            )
            # No "score" key on purpose: comment-only feedback, so a broken judge
            # cannot quietly drag the experiment average toward zero.
            return {"key": "correctness", "comment": f"JUDGE ERROR: unparseable output from {judge_alias}"}

        try:
            score = float(verdict["score"])
        except (TypeError, ValueError):
            failures["count"] += 1
            print(
                f"JUDGE ERROR #{failures['count']}: alias {judge_alias!r} returned a "
                f"non-numeric score {verdict.get('score')!r}.",
                file=sys.stderr,
            )
            return {"key": "correctness", "comment": f"JUDGE ERROR: non-numeric score from {judge_alias}"}

        score = min(max(score, 0.0), 1.0)
        return {"key": "correctness", "score": score, "comment": str(verdict.get("reason", ""))}

    return judge_correctness


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--alias", required=True, help="alias under evaluation (dataset owner), e.g. supervisor")
    ap.add_argument("--candidate", required=True, help="model group to call, e.g. supervisor-candidate")
    ap.add_argument("--dataset", default=None, help="LangSmith dataset name (default: <alias>-golden)")
    ap.add_argument("--max-concurrency", type=int, default=2, help="keep low: free-tier provider rpm")
    ap.add_argument(
        "--judge-alias",
        default=DEFAULT_JUDGE_ALIAS,
        help=f"model group that grades answers (default: {DEFAULT_JUDGE_ALIAS}, from JUDGE_ALIAS)",
    )
    args = ap.parse_args()

    dataset = args.dataset or f"{args.alias}-golden"
    Client().read_dataset(dataset_name=dataset)  # fail fast if missing

    result = evaluate(
        make_target(args.candidate),
        data=dataset,
        evaluators=[make_judge(args.judge_alias)],
        experiment_prefix=f"{args.alias}::{args.candidate}",
        max_concurrency=args.max_concurrency,
        metadata={"alias": args.alias, "candidate_group": args.candidate, "judge": args.judge_alias},
    )
    print(f"\nExperiment: {result.experiment_name}")
    print("Compare runs in LangSmith: Datasets & Experiments ->", dataset)


if __name__ == "__main__":
    main()
