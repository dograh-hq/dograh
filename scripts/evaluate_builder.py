"""Run the agent builder's eval cases with real inference.

Source api/.env and activate the repo venv first. This consumes inference
credits. Each trial creates an agent named "[eval] ..." and a builder
conversation in the given organisation, then archives the agent and deletes the
conversation, so point it at a seeded development organisation.

python -m scripts.evaluate_builder --organization-id 7 --user-id 3 \
    --suite regression --trials 3 --output /tmp/builder-evals.json

Cases live in api/services/workflow/builder_runtime/evals/cases.json. The
regression suite is expected to pass nearly every trial; the capability suite
tracks what the builder cannot do yet.
"""

import argparse
import asyncio
import json
from collections import defaultdict
from pathlib import Path

from api.services.workflow.builder_runtime.evals import CASES, SUITES, case_problems
from api.services.workflow.builder_runtime.evals.runner import eval_user, run_trial


async def evaluate(args) -> bool:
    problems = case_problems()
    if problems:
        raise ValueError("Fix the case file first: " + "; ".join(problems))
    cases = [
        case
        for case in CASES
        if (not args.case or case["id"] in args.case)
        and (args.suite == "all" or case["suite"] == args.suite)
    ]
    if not cases:
        raise ValueError("No cases match")
    user = await eval_user(args.organization_id, args.user_id)
    results = []
    limit = asyncio.Semaphore(args.concurrency)

    async def one(case, trial):
        async with limit:
            result = await run_trial(user, case, trial, keep=args.keep)
        results.append(result)
        failed = [c["check"] for c in result["checks"] if not c["passed"]]
        print(
            f"{'PASS' if result['passed'] else 'FAIL'} {case['id']} #{trial}"
            + (f"  failed: {', '.join(failed)}" if failed else "")
            + (f"  error: {result['error']}" if result["error"] else ""),
            flush=True,
        )
        # Save as results arrive, so an interrupted run keeps what finished.
        if args.output:
            args.output.write_text(json.dumps(summary(results), indent=2, default=str))

    await asyncio.gather(
        *(one(case, trial) for case in cases for trial in range(1, args.trials + 1))
    )
    report = summary(results)
    for suite, stats in report["suites"].items():
        print(f"{suite}: {stats['passed']}/{stats['trials']} trials passed")
    return report["suites"].get("regression", {"failed": 0})["failed"] == 0


def summary(results: list[dict]) -> dict:
    suites: dict = defaultdict(lambda: {"trials": 0, "passed": 0, "failed": 0})
    cases: dict = defaultdict(lambda: {"trials": 0, "passed": 0})
    for result in results:
        stats = suites[result["suite"]]
        stats["trials"] += 1
        stats["passed" if result["passed"] else "failed"] += 1
        cases[result["id"]]["trials"] += 1
        cases[result["id"]]["passed"] += int(result["passed"])
    return {
        "suites": dict(suites),
        "cases": dict(cases),
        "results": sorted(results, key=lambda r: (r["id"], r["trial"])),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--organization-id", required=True, type=int)
    parser.add_argument("--user-id", required=True, type=int)
    parser.add_argument("--suite", default="regression", choices=[*SUITES, "all"])
    parser.add_argument("--case", action="append", help="Run only this case id")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument(
        "--keep",
        action="store_true",
        help="Keep the trial's agent and conversation for inspection",
    )
    parser.add_argument("--output", type=Path)
    raise SystemExit(0 if asyncio.run(evaluate(parser.parse_args())) else 1)
