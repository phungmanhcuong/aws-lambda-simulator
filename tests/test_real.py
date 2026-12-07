"""Every recorded scenario, replayed in the simulator, must give what real AWS Lambda gave (tests/fixtures/real):
the same outcome of every call, the same response fields and the same values, function names, dates and opaque ids
aside. A file's floor is its measured share of agreeing scenarios; the base file must agree completely."""
import copy
import json
import re

import pytest
import simlab
from conftest import FIX, VERSIONS, load, replay, scenario_files

# share of scenarios that must agree, per runtime and recording file (measured; raise when a fix raises it).
# Held-out files were scored once with the engine frozen; their misses are listed in docs/limits.md.
FLOORS = {
    ('3.11', 'base.json'): 1.0,
    ('3.11', 'features_0_2.json'): 0.6,
    ('3.11', 'fixes_0_2.json'): 1.0,
    ('3.11', 'gemini_r1a.json'): 1.0,
    ('3.11', 'gemini_r1b.json'): 0.85,
    ('3.11', 'gemini_r2a.json'): 1.0,
    ('3.11', 'gemini_r2b.json'): 0.96,
    ('3.11', 'holdout_a.json'): 0.97,
    ('3.11', 'holdout_b.json'): 0.89,
    ('3.11', 'more_0_2.json'): 1.0,
    ('3.11', 'p4_lam_h1.json'): 0.84,
    ('3.11', 'p4_lam_r1a.json'): 0.87,
    ('3.11', 'p4_lam_r1b.json'): 0.97,
    ('3.12', 'base.json'): 1.0,
    ('3.12', 'features_0_2.json'): 1.0,
    ('3.12', 'fixes_0_2.json'): 1.0,
    ('3.12', 'gemini_r1a.json'): 1.0,
    ('3.12', 'gemini_r1b.json'): 0.85,
    ('3.12', 'gemini_r2a.json'): 1.0,
    ('3.12', 'gemini_r2b.json'): 0.86,
    ('3.12', 'holdout_a.json'): 0.97,
    ('3.12', 'holdout_b.json'): 0.87,
    ('3.12', 'more_0_2.json'): 1.0,
    ('3.12', 'p4_lam_h1.json'): 0.82,
    ('3.12', 'p4_lam_r1a.json'): 0.9,
    ('3.12', 'p4_lam_r1b.json'): 0.97,
    ('3.13', 'base.json'): 1.0,
    ('3.13', 'features_0_2.json'): 0.8,
    ('3.13', 'fixes_0_2.json'): 1.0,
    ('3.13', 'gemini_r1a.json'): 1.0,
    ('3.13', 'gemini_r1b.json'): 0.87,
    ('3.13', 'gemini_r2a.json'): 1.0,
    ('3.13', 'gemini_r2b.json'): 0.93,
    ('3.13', 'holdout_a.json'): 0.97,
    ('3.13', 'holdout_b.json'): 0.93,
    ('3.13', 'more_0_2.json'): 1.0,
    ('3.13', 'p4_lam_h1.json'): 0.84,
    ('3.13', 'p4_lam_r1a.json'): 0.9,
    ('3.13', 'p4_lam_r1b.json'): 0.94,
    # 0.4.0: layer APIs by ARN, recursion and runtime configs, python3.14/3.15, code from S3
    ('3.11', 'features_0_3.json'): 1.0, ('3.12', 'features_0_3.json'): 1.0, ('3.13', 'features_0_3.json'): 1.0,
    # holdout_r5: Gemini's held-out file for 0.4.0, scored once on the frozen 0.4.0 (11, 13, 13 of 22)
    ('3.11', 'holdout_r5.json'): 0.68, ('3.12', 'holdout_r5.json'): 0.77, ('3.13', 'holdout_r5.json'): 0.77,
}


@pytest.mark.parametrize("version,name", [(v, n) for v in VERSIONS for n in scenario_files()])
def test_scenarios_agree_with_real_lambda(version, name):
    real = {r["name"]: r for r in load(f"real@{version}", name)}
    got = {sc["name"]: replay(sc, version) for sc in load("scenarios", name) if sc["name"] in real}
    rows = [simlab.compare(real[n], g) for n, g in got.items()]
    share = sum(r["agrees"] for r in rows) / len(rows)
    failing = [r["name"] for r in rows if not r["agrees"]]
    first = ""
    if failing:                                   # the first differing step, to see what differs where it fails
        r, g = real[failing[0]], got[failing[0]]
        i = next((k for k, (a, b) in enumerate(zip(r["steps"], g["steps"])) if a != b), 0)
        first = f"\n  real: {json.dumps(r['steps'][i])[:600]}\n  here: {json.dumps(g['steps'][i])[:600]}"
    assert share >= FLOORS.get((version, name), 0.0), \
        f"python{version}: {len(failing)} of {len(rows)} scenarios differ from real Lambda: {failing[:8]}{first}"


def test_the_comparison_can_fail():
    """A recording agrees with itself, and one changed value or error code is reported."""
    real = load("real@3.12", "base.json")
    assert all(simlab.compare(r, r)["agrees"] for r in real)
    caught = total = 0
    for r in real:
        for i, step in enumerate(r["steps"]):
            other = copy.deepcopy(r)
            x = other["steps"][i]
            if x.get("ok") and x["response"]:
                x["response"][sorted(x["response"])[0]] = "PLANTED"
            elif x.get("ok") is False:
                x["error"]["Code"] = "Planted"
            else:
                continue
            total += 1
            caught += not simlab.compare(r, other)["agrees"]
    assert total > 80 and caught == total


def test_fixtures_hold_no_account_data():
    for path in FIX.rglob("*.json"):
        text = path.read_text()
        assert not re.search(r"\b(?!0{12})\d{12}\b", text), f"12-digit number in {path.name}"
        assert not re.search(r"AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}", text), f"access key pattern in {path.name}"
        # a resource name of a recording run (simtest-<10 hex>-...); fixed example names such as simtest-rule are fine
        assert not re.search(r"simtest-[0-9a-f]{10}-", json.dumps(json.loads(text))), f"function name in {path.name}"
