import json
import sys
from pathlib import Path

import boto3
import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import simlab  # noqa: E402

from lambda_simulator import Simulator  # noqa: E402

FIX = HERE / "fixtures"


def scenario_files() -> list:
    return sorted(p.name for p in (FIX / "real").glob("*.json"))


def replay(scenario: dict) -> dict:
    """Run one scenario in a fresh simulator and return its masked recording."""
    with Simulator() as sim:
        client = boto3.client("lambda", region_name=simlab.REGION, aws_access_key_id="testing",
                              aws_secret_access_key="testing")
        return simlab.mask(simlab.run(scenario, client))


@pytest.fixture()
def lam():
    with Simulator() as sim:
        client = boto3.client("lambda", region_name="ap-southeast-1", aws_access_key_id="testing",
                              aws_secret_access_key="testing")
        client.simulator = sim
        yield client


def load(kind: str, name: str) -> list:
    return json.loads((FIX / kind / name).read_text())
