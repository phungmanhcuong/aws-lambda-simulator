"""Every recorded scenario, replayed in the simulator, must give what real AWS Lambda gave (tests/fixtures/real):
the same outcome of every call, the same response fields and the same values, function names, dates and opaque ids
aside. A file's floor is its measured share of agreeing scenarios; the base file must agree completely.

Written as stories (mockkit): Given / When / Then."""
import copy
import json
import re

import pytest
import simlab
from conftest import FIX, VERSIONS, load, replay, scenario_files
from mockkit.story import feature

pytestmark = feature("Agreement with real Lambda")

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
def test_scenarios_agree_with_real_lambda(story, version, name):
    """The simulator answers the recorded scenarios as real Lambda did."""
    story.given(f"the scenarios of {name}, as real Lambda answered them for python{version}")
    real = {r["name"]: r for r in load(f"real@{version}", name)}
    floor = FLOORS[version, name]
    with story.when("each scenario is replayed on a fresh simulator") as replayed:
        replayed.value = got = {sc["name"]: replay(sc, version) for sc in load("scenarios", name) if sc["name"] in real}
    with story.then(f"at least {floor:.0%} of the scenarios agree, in every outcome, field and value"):
        failing = [n for n, g in got.items() if not simlab.compare(real[n], g)["agrees"]]
        first = ""
        if failing:                                   # the first differing step, to see what differs where it fails
            r, g = real[failing[0]], got[failing[0]]
            i = next((k for k, (a, b) in enumerate(zip(r["steps"], g["steps"])) if a != b), 0)
            first = f"\n  real: {json.dumps(r['steps'][i])[:600]}\n  here: {json.dumps(g['steps'][i])[:600]}"
        assert 1 - len(failing) / len(got) >= floor, \
            f"python{version}: {len(failing)} of {len(got)} scenarios differ from real Lambda: {failing[:8]}{first}"


def changed(recording):
    """Copies of a recording, each with one answer or error code changed."""
    for i in range(len(recording["steps"])):
        other = copy.deepcopy(recording)
        step = other["steps"][i]
        if step.get("ok") and step["response"]:
            step["response"][sorted(step["response"])[0]] = "PLANTED"
        elif step.get("ok") is False:
            step["error"]["Code"] = "Planted"
        else:
            continue
        yield other


def test_the_comparison_can_fail(story):
    """The comparison is no rubber stamp: one changed value or error code is reported."""
    story.given("the base recordings")
    real = load("real@3.12", "base.json")
    with story.when("each is compared with itself, and with copies that have one answer changed"):
        same = [simlab.compare(r, r)["agrees"] for r in real]
        noticed = [not simlab.compare(r, other)["agrees"] for r in real for other in changed(r)]
    with story.then("each agrees with itself"):
        assert all(same)
    with story.then("every one of more than 80 changes is noticed"):
        assert len(noticed) > 80 and all(noticed)


def test_fixtures_hold_no_account_data(story):
    """The recordings can be public: no account number, access key or function name of the recording account is in them."""
    story.given("every recording and scenario file")
    texts = {path.name: path.read_text() for path in FIX.rglob("*.json")}
    with story.when("they are searched for account data") as found:
        found.value = [(name, m) for name, text in texts.items()
                       for m in re.findall(r"\b(?!0{12})\d{12}\b|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}", text)]
        # a resource name of a recording run (simtest-<10 hex>-...); fixed example names such as simtest-rule are fine
        found.value += [(name, m) for name, text in texts.items()
                        for m in re.findall(r"simtest-[0-9a-f]{10}-", json.dumps(json.loads(text)))]
    with story.then("there is none"):
        assert found.value == []
