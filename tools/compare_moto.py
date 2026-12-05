#!/usr/bin/env python3
"""Run every scenario of tests/fixtures/scenarios on moto and compare with the recordings of real Lambda.

    pip install "moto[awslambda]" && python tools/compare_moto.py
"""
import json
import sys
from pathlib import Path

import boto3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
import simlab  # noqa: E402
from moto import mock_aws  # noqa: E402

for path in sorted((ROOT / "tests/fixtures/real").glob("*.json")):
    real = {r["name"]: r for r in json.loads(path.read_text())}
    rows = []
    for sc in json.loads((ROOT / "tests/fixtures/scenarios" / path.name).read_text()):
        with mock_aws():
            client = boto3.client("lambda", region_name=simlab.REGION, aws_access_key_id="testing",
                                  aws_secret_access_key="testing")
            rows.append(simlab.compare(real[sc["name"]], simlab.mask(simlab.run(sc, client))))
    steps = [s for r in rows for s in r["steps"]]
    share = lambda k: f"{100 * sum(s[k] for s in steps) / len(steps):.1f}%"
    print(f"{path.name}: moto agrees on {sum(r['agrees'] for r in rows)} of {len(rows)} scenarios; "
          f"outcome {share('outcome')}, fields {share('keys')}, values {share('values')}")
