"""A test that fails with `net::ERR_NO_BUFFER_SPACE` gets the temporary ports per program into its report: full runs have
failed with it on a machine whose Windows log says the ports run out, and the log names no program."""
import subprocess
import sys
from collections import Counter

import pytest

MARK = "ERR_NO_BUFFER_SPACE"
FIRST_TEMPORARY_PORT = 49152


def ports_per_program(netstat: str, names: dict) -> str:
    """`netstat -ano` as "TCP program(pid): n" lines, temporary local ports only, the largest holders first."""
    held = {}
    for line in netstat.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0] not in ("TCP", "UDP") or not parts[-1].isdigit():
            continue
        port = parts[1].rsplit(":", 1)[-1]
        if port.isdigit() and int(port) >= FIRST_TEMPORARY_PORT:
            held.setdefault((parts[0], parts[-1]), set()).add(port)
    counts = Counter({k: len(v) for k, v in held.items()})
    return "\n".join(f"{protocol} {names.get(pid, '?')}({pid}): {n}" for (protocol, pid), n in counts.most_common(15)) \
        or "no temporary port is held"


def _ports_now() -> str:
    if sys.platform != "win32":
        return "ports are listed on Windows only"
    def out(*cmd):
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=30).stdout
    try:
        names = {row[1]: row[0] for row in (l.strip().strip('"').split('","') for l in out("tasklist", "/fo", "csv", "/nh")
                                            .splitlines()) if len(row) > 1}
        return ports_per_program(out("netstat", "-ano"), names)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the ports could not be listed: {exc}"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed and MARK in str(report.longrepr):
        report.sections.append(("temporary ports at the failure, per program", _ports_now()))
