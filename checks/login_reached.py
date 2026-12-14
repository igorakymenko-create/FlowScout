"""A login check for a site whose crawls cannot be a baseline (Dec 2026, orangehrm-demo: a public demo other
visitors edit, so which flows a crawl finds changes by itself). It asks one thing of a crawl: did signing in
work, and were the named pages reached after it.

    flowscout crawl --config configs/orangehrm-demo.json --out runs/orangehrm-check --no-state
    python checks/login_reached.py runs/orangehrm-check --config configs/orangehrm-demo.json

The config names what to expect:
    "login_check": {"submit": "Login", "reached": ["/dashboard/index", "/admin/viewSystemUsers"]}

Exit 0: passed. Exit 1: failed. Exit 2: not a result (no crawl to judge, or the start page was never read)."""
import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

PASSED, FAILED, NO_RESULT = 0, 1, 2


def judge(run: dict, expected: dict) -> tuple[int, list[str]]:
    """(exit code, lines to show) for a run as saved in flows.json."""
    states = run.get("states") or {}
    if not states:
        return NO_RESULT, ["NOT A RESULT: the run read no page at all (was the site up?)"]
    submit = f'Fill form and submit "{expected["submit"]}"'
    start = urlsplit(run["start_url"]).path

    def path_of(fp):
        state = states.get(fp)
        return urlsplit(state["url_pattern"]).path if state else None

    signed_in = []          # flows whose first step submitted the form and left the start page
    for flow in run.get("flows", []):
        steps = flow["transitions"]
        if (steps and steps[0]["action_label"].startswith(submit) and steps[0]["outcome"] in ("ok", "revisit")
                and path_of(steps[0]["to_fp"]) not in (None, start)):
            signed_in.append(steps)
    if not signed_in:
        return FAILED, [f"FAIL: no run of {submit} left the sign-in page"]
    after = {path_of(step["to_fp"]) for steps in signed_in for step in steps} - {None}
    lines, missing = [f"ok    {submit} signed in"], 0
    for page in expected["reached"]:
        found = any(p.endswith(page) for p in after)
        missing += not found
        lines.append(f"{'ok   ' if found else 'FAIL '} {page}{'' if found else ' was not reached after signing in'}")
    lines.append("FAIL" if missing else "PASS")
    return (FAILED if missing else PASSED), lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_dir", help="the folder a crawl wrote")
    parser.add_argument("--config", required=True, help="the config that names what to expect (login_check)")
    args = parser.parse_args(argv)
    try:
        expected = json.loads(Path(args.config).read_text(encoding="utf-8"))["login_check"]
        if not expected["submit"] or not expected["reached"]:
            raise KeyError("submit / reached")
    except (OSError, ValueError, KeyError) as exc:
        print(f"NOT A RESULT: {args.config} has no usable login_check ({type(exc).__name__}: {exc})")
        return NO_RESULT
    try:
        run = json.loads((Path(args.run_dir) / "flows.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"NOT A RESULT: no readable flows.json in {args.run_dir} ({type(exc).__name__})")
        return NO_RESULT
    code, lines = judge(run, expected)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
