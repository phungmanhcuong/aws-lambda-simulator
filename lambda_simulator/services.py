"""boto3 inside a handler, answered by the simulators of the process that runs the tests.

The handler runs in a child process, where no simulator is. For the services named in `Simulator(handler_services=...)`
the child sends each call to its parent, and the parent makes it with a boto3 client of its own, which the simulators
answer. Nothing is sent to AWS: a call that no simulator answers is stopped before the request leaves.

This file is used on both sides. The child loads it by its path, so it imports nothing of the package."""
from __future__ import annotations

import base64
import datetime
import decimal
import io
import json

_TAG = "__lambda_simulator__"


# ------------------------------------------------------------------------------------- values as JSON and back
def pack(value):
    """A value of a boto3 call as JSON can hold it: bytes, streams, dates, decimals and sets are tagged."""
    if isinstance(value, dict):
        return {_TAG: "map", "v": [[pack(k), pack(v)] for k, v in value.items()]}
    if isinstance(value, (list, tuple)):
        return [pack(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return {_TAG: "bytes", "v": base64.b64encode(bytes(value)).decode()}
    if isinstance(value, datetime.datetime):
        return {_TAG: "date", "v": value.isoformat()}
    if isinstance(value, decimal.Decimal):
        return {_TAG: "decimal", "v": str(value)}
    if isinstance(value, (set, frozenset)):
        return {_TAG: "set", "v": [pack(v) for v in value]}
    if hasattr(value, "read"):
        data = value.read()
        return {_TAG: "stream", "v": base64.b64encode(data.encode() if isinstance(data, str) else data).decode()}
    if value is None or isinstance(value, (str, int, float)):
        return value
    raise TypeError(f"{type(value).__name__} cannot be sent between a handler and the simulators")


def unpack(value):
    if isinstance(value, list):
        return [unpack(v) for v in value]
    if not isinstance(value, dict):
        return value
    kind, v = value[_TAG], value["v"]
    if kind == "map":
        return {unpack(k): unpack(x) for k, x in v}
    if kind == "bytes":
        return base64.b64decode(v)
    if kind == "date":
        return datetime.datetime.fromisoformat(v)
    if kind == "decimal":
        return decimal.Decimal(v)
    if kind == "set":
        return {unpack(x) for x in v}
    from botocore.response import StreamingBody
    data = base64.b64decode(v)
    return StreamingBody(io.BytesIO(data), len(data))


# ------------------------------------------------------------------------------------------- in the child
def install(names: list, ask):
    """Answer the boto3 calls to these services through `ask(request) -> answer`. Validation, resources, paginators,
    waiters and modeled exceptions stay botocore's own. Without boto3 in reach there is nothing to do."""
    try:
        import botocore.awsrequest
        import botocore.client
    except ImportError:
        return
    original = botocore.client.BaseClient._make_api_call

    def keep(params, context, **kw):
        context["lambda_simulator_call"] = params

    def answer(model, params, context, **kw):
        reply = json.loads(ask(json.dumps({
            "service": model.service_model.service_name, "operation": model.name, "region": context.get("client_region"),
            "params": pack(context.get("lambda_simulator_call") or {})})))
        parsed = unpack(reply["parsed"])
        status = parsed["ResponseMetadata"].get("HTTPStatusCode", 200)
        return botocore.awsrequest.AWSResponse(params.get("url", ""), status, {}, None), parsed

    def make_api_call(client, operation_name, api_params):
        if client.meta.service_model.service_name in names and not client.__dict__.get("_answered_by_parent"):
            client.__dict__["_answered_by_parent"] = True
            client.meta.events.register_last("before-parameter-build", keep)
            client.meta.events.register_first("before-call", answer)
        return original(client, operation_name, api_params)

    botocore.client.BaseClient._make_api_call = make_api_call


# ------------------------------------------------------------------------------------------ in the parent
class NoSimulator(Exception):
    """A handler called a service that no running simulator answers."""


def _client(service: str, region: str):
    import boto3
    client = boto3.session.Session().client(service, region_name=region, aws_access_key_id="testing", aws_secret_access_key="testing")

    def stop(event_name="", **kw):
        operation = event_name.rsplit(".", 1)[-1]
        raise NoSimulator(f"the handler called {service}.{operation}, and no simulator of {service} is running")
    client.meta.events.register_last("before-send", stop)
    return client


def perform(request: str, clients: dict) -> str:
    """Make the call a child asked for, and return its answer. Raises NoSimulator instead of reaching AWS. `clients` holds
    the clients of one invocation by service and region: to make one takes far longer than a simulated call."""
    from botocore.exceptions import ClientError
    call = json.loads(request)
    service, operation = call["service"], call["operation"]
    key = service, call["region"] or "us-east-1"
    if key not in clients:
        clients[key] = _client(*key)
    client = clients[key]
    try:
        parsed = client._make_api_call(operation, unpack(call["params"]))
    except ClientError as e:
        parsed = e.response
    return json.dumps({"parsed": pack(parsed)})
