"""Answer boto3 Lambda calls from the in-memory engine.

botocore emits `before-call` after it has validated and serialized a request; a handler that returns
(http response, parsed response) is used instead of sending the request. Everything else in botocore still runs:
parameter validation, the resource layer that converts Python values, modeled exceptions.
"""
from __future__ import annotations

import random
import threading
import uuid
import weakref
from typing import Optional

import botocore.awsrequest
import botocore.client

from .engine import Engine, LambdaError

_ID = "aws-lambda-simulator"


class Simulator:
    """Local Lambda for every boto3 / botocore Lambda client in the process.

        with Simulator() as sim:
            boto3.client("lambda").invoke(FunctionName="resize")
    """

    VERSIONS = ("3.11", "3.12", "3.13", "3.14")      # the Python runtimes simulated; 3.12 is the default

    def __init__(self, python=None, role_can_invoke: bool = False, version: str = "3.12",
                 seed: Optional[int] = None):
        version = str(version).replace("python", "")
        if version not in self.VERSIONS:
            raise ValueError(f"Python {version} is not simulated: choose one of {', '.join(self.VERSIONS)}")
        self.version = version
        self.engine = Engine(python=python, version=version)
        self.engine.role_can_invoke = role_can_invoke      # may the execution role invoke a destination function
        self.seed = seed                                   # which versions a weighted alias invokes: the same with one seed
        self.engine.random = random.Random(seed)
        self._lock = threading.RLock()
        self.calls: list = []
        self._clients: list = []
        self._original = None

    # -- life cycle
    def start(self) -> "Simulator":
        if self._original is not None:
            return self
        original = botocore.client.BaseClient._make_api_call
        sim = self

        def make_api_call(client, operation_name, api_params):
            if client.meta.service_model.service_name == "lambda":
                sim._attach(client)
            return original(client, operation_name, api_params)

        self._original = original
        botocore.client.BaseClient._make_api_call = make_api_call
        return self

    def stop(self):
        if self._original is None:
            return
        botocore.client.BaseClient._make_api_call = self._original
        self._original = None
        for ref in self._clients:
            client = ref()
            if client is not None:
                client.meta.events.unregister("before-parameter-build.lambda", unique_id=_ID + "-params")
                client.meta.events.unregister("before-call.lambda", unique_id=_ID + "-call")
                client.__dict__.pop("_lambda_simulator", None)
        self._clients = []
        self.engine.close()

    def reset(self):
        """Drop every function, layer, mapping and recorded call; keep the runtime version and options."""
        can, s3 = self.engine.role_can_invoke, getattr(self.engine, "s3", None)
        if hasattr(self.engine, "close"):
            self.engine.close()                 # its warm worker processes and folders go with it
        self.engine = type(self.engine)(python=self.engine.python, version=self.version)
        self.engine.role_can_invoke, self.engine.s3, self.engine.random = can, s3, random.Random(self.seed)
        self.calls.clear()

    def add_destination(self, arn: str, callback=None):
        """Make `arn` valid as a destination of asynchronous invocations (real Lambda accepts only destinations that
        exist). `callback(record)` is called with each invocation record sent there."""
        self.engine.destinations[arn] = callback

    __enter__ = start

    def __exit__(self, *exc):
        self.stop()

    def _attach(self, client):
        if client.__dict__.get("_lambda_simulator") is self:
            return
        client.__dict__["_lambda_simulator"] = self
        client.meta.events.register_last("before-parameter-build.lambda", self._keep_params, unique_id=_ID + "-params")
        client.meta.events.register_first("before-call.lambda", self._answer, unique_id=_ID + "-call")
        self._clients.append(weakref.ref(client))

    # -- handlers
    @staticmethod
    def _keep_params(params, context, **kwargs):
        context["lambda_simulator_params"] = params

    def _answer(self, model, params, context, **kwargs):
        with self._lock:                # one call at a time: a function's process answers one invocation after another
            return self._answer_locked(model, params, context)

    def _answer_locked(self, model, params, context):
        api = dict(context.get("lambda_simulator_params") or {})
        self.calls.append((model.name, api))
        request_id = uuid.uuid4().hex.upper()
        status = 200
        try:
            parsed = self.engine.call(model.name, api, {"region": context.get("client_region") or "us-east-1"})
        except LambdaError as e:
            status = e.status
            parsed = {"Error": {"Message": e.message, "Code": e.code}, "Message": e.message, "message": e.message,
                      **({"Type": e.kind} if e.kind else {})}
        status = parsed.pop("_status", status)
        parsed["ResponseMetadata"] = {"RequestId": request_id, "HTTPStatusCode": status, "HTTPHeaders": {},
                                      "RetryAttempts": 0}
        http = botocore.awsrequest.AWSResponse(params.get("url", ""), status, {"x-amzn-requestid": request_id}, None)
        return http, parsed
