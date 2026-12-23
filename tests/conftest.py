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


VERSIONS = ("3.11", "3.12", "3.13")


def scenario_files() -> list:
    return sorted(p.name for p in (FIX / "real@3.12").glob("*.json"))


def runtime_of(scenario: dict, version: str) -> dict:
    """The scenario with python3.12 (the runtime the files were written for) changed to python<version>."""
    return json.loads(json.dumps(scenario).replace('"python3.12"', f'"python{version}"'))


def replay(scenario: dict, version: str = "3.12") -> dict:
    """Run one scenario in a fresh simulator of a runtime and return its masked recording."""
    scenario = runtime_of(scenario, version)
    with Simulator(version=version) as sim:
        sim.engine.s3 = NoBuckets()                    # code from S3 is read here, never from the network
        client = boto3.client("lambda", region_name=simlab.REGION, aws_access_key_id="testing",
                              aws_secret_access_key="testing")
        return simlab.mask(simlab.run(scenario, client))


class NoBuckets:
    """An S3 client where no bucket exists (the recordings use a bucket that does not exist)."""
    def get_object(self, Bucket, Key, **kw):
        import botocore.exceptions
        raise botocore.exceptions.ClientError({"Error": {"Code": "NoSuchBucket",
                                                         "Message": "The specified bucket does not exist"}}, "GetObject")


@pytest.fixture()
def lam():
    with Simulator() as sim:
        client = boto3.client("lambda", region_name="ap-southeast-1", aws_access_key_id="testing",
                              aws_secret_access_key="testing")
        client.simulator = sim
        yield client


def load(kind: str, name: str) -> list:
    return json.loads((FIX / kind / name).read_text())


# pyproject addopts switch the pytest11 entry point off here (so coverage sees the package imported), so the
# fixtures are loaded below; PLUGIN_INSTALLED tells test_docs whether a plain pytest run gets them
import importlib.metadata as _md  # noqa: E402

PLUGIN_INSTALLED = any(ep.value == "lambda_simulator.pytest_plugin" for ep in _md.entry_points(group="pytest11"))
pytest_plugins = ["lambda_simulator.pytest_plugin"]
