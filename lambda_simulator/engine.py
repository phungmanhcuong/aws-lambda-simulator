"""The Lambda engine: functions, versions and aliases in memory; Invoke runs the Python handler in a child process.

Response shapes, error codes and messages follow recordings of real AWS Lambda (tests/fixtures/real).
"""
from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import importlib.util
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from typing import Optional

from . import payload as payload_check
from .checks import bad_value, not_simulated
from .common import ACCOUNT, RETIRED, LambdaError, NotSimulated, constraint, invalid, not_found
from .extras import Extras, Streams
from .layers import Layers
from .more import More
from .services import NoSimulator, perform
from .sources import Sources

BOOTSTRAP = str(Path(__file__).with_name("bootstrap.py"))
BOTO3 = ("boto3", "botocore", "s3transfer", "jmespath", "dateutil", "urllib3", "six")      # what boto3 needs to be imported
CHAIN = 100                 # so many Event invocations may follow from one call; more is taken for a loop
RUNTIMES = {"python3.8", "python3.9", "python3.10", "python3.11", "python3.12", "python3.13", "python3.14", "python3.15"}
OTHER_RUNTIMES = {"nodejs18.x", "nodejs20.x", "nodejs22.x", "nodejs24.x", "nodejs26.x", "java8.al2", "java11", "java17",
                  "java21", "java25", "ruby3.2", "ruby3.3", "ruby3.4", "ruby4.0", "dotnet6", "dotnet8", "dotnet10",
                  "provided.al2", "provided.al2023"}
NAME_PATTERN = (r"(arn:(aws[a-zA-Z-]*)?:lambda:)?((eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\d{1}:)?(\d{12}:)?"
                r"(function:)?([a-zA-Z0-9-_]+)(:(\$LATEST|[a-zA-Z0-9-_]+))?")
ONLY_FUNCTIONS = ("This operation is permitted on Lambda functions only. Aliases and versions do not support this "
                  "operation. Please specify either a function name or an unqualified function ARN.")
BAD_TAGS = ("One or more of your tags had a problem, please ensure none of your tag names start with \"aws:\", none are "
            "empty, and there are no duplicate tags")
def _logging(given, name: str) -> dict:
    """LoggingConfig as Lambda keeps it: the format, the levels of the JSON format, and the function's own log group."""
    given = dict(given or {})
    out = {"LogFormat": given.get("LogFormat", "Text")}
    for key in ("ApplicationLogLevel", "SystemLogLevel"):
        if out["LogFormat"] == "JSON" or given.get(key):
            out[key] = given.get(key) or "INFO"
    out["LogGroup"] = given.get("LogGroup") or f"/aws/lambda/{name}"
    return out


RESERVED_ENV = ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_KEY",
                "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
                "AWS_LAMBDA_FUNCTION_NAME", "AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "AWS_LAMBDA_FUNCTION_VERSION",
                "AWS_LAMBDA_LOG_GROUP_NAME", "AWS_LAMBDA_LOG_STREAM_NAME", "AWS_LAMBDA_RUNTIME_API", "LAMBDA_TASK_ROOT",
                "LAMBDA_RUNTIME_DIR", "_HANDLER", "_X_AMZN_TRACE_ID")    # AWS_EXECUTION_ENV and
#                       AWS_LAMBDA_INITIALIZATION_TYPE may be set (recorded)
SUCCESS = {"CreateFunction": 201, "PublishVersion": 201, "CreateAlias": 201, "DeleteFunction": 204, "DeleteAlias": 204,
           "TagResource": 204, "UntagResource": 204, "DeleteFunctionConcurrency": 204}
REASONS = ("StateReason", "StateReasonCode", "LastUpdateStatusReason", "LastUpdateStatusReasonCode")
ALIAS_NAME = re.compile(r"(?!^[0-9]+$)([a-zA-Z0-9-_]+)")


def check_tags(tags: dict, existing: int = 0):
    if any(k == "" or k.lower().startswith("aws:") for k in tags):
        raise invalid(BAD_TAGS)
    shown = "{" + ", ".join(f"{k}={v}" for k, v in tags.items()) + "}"
    allowed = re.compile(r"[\w\s.:/=+\-@]*")
    pattern = "Member must satisfy regular expression pattern: ([\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]*)"
    if any(len(k) > 128 or not allowed.fullmatch(k) for k in tags):
        raise constraint(shown, "tags", "Map keys must satisfy constraint: [Member must have length less than or equal "
                                        "to 128, Member must have length greater than or equal to 1, " + pattern + "]")
    if any(len(v) > 256 or not allowed.fullmatch(v) for v in tags.values()):
        raise constraint(shown, "tags", "Map value must satisfy constraint: [Member must have length less than or "
                                        "equal to 256, Member must have length greater than or equal to 0, " + pattern
                                        + ", Member must not be null]")
    if existing + len(tags) > 50:
        raise invalid("Number of tags exceeds resource tag limit.")


class Function:
    def __init__(self, name: str):
        self.name = name
        self.latest: dict = {}
        self.versions: dict = {}          # "1" -> config snapshot
        self.aliases: dict = {}
        self.next_version = 1
        self.changes = 0                  # how often $LATEST was updated: PublishVersion makes a version when it has grown
        self.tags: dict = {}
        self.concurrency: Optional[int] = None
        self.invoke_configs: dict = {}    # qualifier ("$LATEST", a version, an alias) -> event invoke configuration
        self.urls: dict = {}              # None or an alias -> function URL configuration
        self.policies: dict = {}          # None or a qualifier -> {"Statement": [...], "RevisionId"}


def find_python(runtime: str, fallback: str) -> str:
    """The local interpreter for a runtime (python3.11 runs on Python 3.11 when one is installed), else the fallback.
    A candidate counts only when it starts and reports that version: a pyenv shim of another version does not."""
    import glob
    import os
    import shutil
    import subprocess
    wanted = runtime.replace("python", "")
    home = os.path.expanduser("~")
    candidates = [shutil.which(f"python{wanted}")]
    candidates += sorted(glob.glob(f"{home}/.pyenv/versions/{wanted}*/bin/python{wanted}"), reverse=True)
    candidates += sorted(glob.glob(f"{home}/.local/share/uv/python/cpython-{wanted}*/bin/python{wanted}"), reverse=True)
    candidates += [f"/opt/homebrew/bin/python{wanted}", f"/usr/local/bin/python{wanted}", f"/usr/bin/python{wanted}"]
    late = None
    for found in candidates:
        if not found or not os.path.exists(found):
            continue
        try:
            got = subprocess.run([found, "-c", "import sys; print(sys.executable); print('%d.%d' % sys.version_info[:2])"],
                                 capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        lines = got.stdout.split()
        if got.returncode == 0 and len(lines) == 2 and lines[1] == wanted:
            if lines[0].startswith("/opt/"):      # under /opt, where Lambda mounts layers: only as a last resort
                late = late or lines[0]
                continue
            return lines[0]                       # the interpreter itself, not a shim that adds to the environment
    return late or fallback


class Engine(Extras, Streams, Sources, More, Layers):
    def __init__(self, python: Optional[str] = None, version: str = "3.12"):
        self.version = version             # the runtime a function gets when CreateFunction names none
        self._pythons: dict = {}           # runtime -> the local interpreter that runs it
        self.functions: dict = {}
        self.layers: dict = {}             # layer name -> {"next": n, "versions": {n: {...}}}
        self.mappings: dict = {}           # UUID -> event source mapping
        self.enabled: dict = {}            # UUID -> whether poll() reads its queue or stream
        self.positions: dict = {}          # UUID -> {shard: (last sequence number read, failed attempts)}
        self.sqs = self.dynamodb = None    # where poll() finds the queues and streams
        self.services: tuple = ()          # the services whose boto3 calls inside a handler the simulators answer
        self.depth = 0                     # how many handlers are running: one that invokes another function makes two
        self.later: list = []              # Event invocations a running handler asked for
        self.destinations: dict = {}       # ARN -> a callable that receives the invocation record, or None
        self.delivered: list = []          # what asynchronous invocations sent to their destinations
        self.python = python or sys.executable
        self.region = "us-east-1"
        self.code: dict = {}               # CodeSha256 -> zip bytes
        self._dirs: dict = {}
        self._sandboxes: dict = {}         # (function, version, generation) -> its execution environment
        self.retired: dict = {}            # name of a deleted function -> the version number it had reached
        self.random = random.Random()      # chooses the version a weighted alias invokes
        self.invocations: list = []        # (function, version, event, outcome) of asynchronous invocations too

    def close(self):
        for box in self._sandboxes.values():
            box.close()
        self._sandboxes = {}
        for d in self._dirs.values():
            shutil.rmtree(d, ignore_errors=True)
        self._dirs = {}

    def call(self, operation: str, params: dict, request: dict) -> dict:
        method = getattr(self, "op_" + operation, None)
        if method is None:
            raise NotSimulated(f"lambda.{operation} is not simulated")
        self.region = request.get("region") or "us-east-1"
        refused = not_simulated(operation, params)
        if refused:
            raise NotSimulated(f"lambda.{operation} with {', '.join(refused)} is not simulated")
        wrong = bad_value(operation, params)
        if wrong is not None:
            raise constraint(wrong[1], wrong[0], f"Member must satisfy enum value set: [{', '.join(wrong[2])}]")
        self._settle()
        out = method(params)
        self._run_later()
        if operation in SUCCESS and "_status" not in out:
            out["_status"] = SUCCESS[operation]
        return out

    # -- names
    def _arn(self, name: str, qualifier: Optional[str] = None) -> str:
        return f"arn:aws:lambda:{self.region}:{ACCOUNT}:function:{name}" + (f":{qualifier}" if qualifier else "")

    @staticmethod
    def _split(ref: str) -> tuple:
        parts = ref.split(":")
        if parts[0] == "arn":
            match = re.fullmatch(NAME_PATTERN, ref)
            if match is None:
                raise constraint(ref, "functionName", "Member must satisfy regular expression pattern: " + NAME_PATTERN)
            return match.groups()[-3], match.groups()[-1]            # the pattern's last groups: name, ":q", q
        if "function" in parts[:-1]:
            i = parts.index("function")
            return parts[i + 1], (parts[i + 2] if len(parts) > i + 2 else None)
        return parts[0], (parts[1] if len(parts) > 1 else None)

    def _find(self, p: dict, key: str = "FunctionName", implied: Optional[str] = None) -> tuple:
        """(function, qualifier or None). `implied`: the qualifier named in the not-found message when none is given."""
        name, q = self._split(p[key])
        if q and p.get("Qualifier") and p["Qualifier"] != q:
            raise invalid("The derived qualifier from the function name does not match the specified qualifier.")
        q = p.get("Qualifier") or q
        fn = self.functions.get(name)
        if fn is None:
            raise not_found("Function not found: " + self._arn(name, q or implied))
        return fn, q

    def _config(self, fn: Function, q: Optional[str], implied: Optional[str] = None) -> tuple:
        """(config, version label, qualifier used in the ARN)."""
        if q in (None, "$LATEST"):
            return fn.latest, "$LATEST", q
        if q in fn.aliases:
            v = fn.aliases[q]["FunctionVersion"]
            return (fn.latest if v == "$LATEST" else fn.versions[v]), v, q
        if q in fn.versions:
            return fn.versions[q], q, q
        raise not_found("Function not found: " + self._arn(fn.name, q))

    def _routed(self, fn: Function, q: Optional[str]) -> tuple:
        """(config, version) that one invocation runs: an alias with a RoutingConfig sends a share to its other version."""
        c, version, _ = self._config(fn, q)
        weights = ((fn.aliases.get(q) or {}).get("RoutingConfig") or {}).get("AdditionalVersionWeights") or {}
        for other, weight in weights.items():
            if self.random.random() < weight:
                return fn.versions[other], other
        return c, version

    # -- state
    def _settle(self):
        """A create or an update is in progress until the next call; real Lambda needs about a second."""
        for fn in self.functions.values():
            for c in [fn.latest, *fn.versions.values()]:
                if c.pop("_pending", None):
                    if not c.pop("_keep_revision", False):      # a version published with a code update keeps its own
                        c["RevisionId"] = str(uuid.uuid4())
                    for k in REASONS:
                        c.pop(k, None)
                    c["State"], c["LastUpdateStatus"] = "Active", "Successful"

    def _view(self, fn: Function, c: dict, arn_qualifier: Optional[str], listing: bool = False) -> dict:
        out = {k: copy.deepcopy(v) for k, v in c.items() if not k.startswith("_")}
        out["FunctionArn"] = self._arn(fn.name, arn_qualifier)
        if listing:
            for k in ("State", "LastUpdateStatus", *REASONS, "RuntimeVersionConfig"):
                out.pop(k, None)
        return out

    @staticmethod
    def _now() -> str:
        return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "000+0000"

    def _store_code(self, raw) -> tuple:
        raw = raw.encode() if isinstance(raw, str) else bytes(raw)
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if z.testzip() is not None:
                    raise zipfile.BadZipFile
                empty = not z.namelist()
            if empty:
                raise invalid("Uploaded file must be a non-empty zip")
        except (zipfile.BadZipFile, ValueError, OSError):
            raise invalid("Could not unzip uploaded file. Please check your file, then try to upload again.") from None
        sha = base64.b64encode(hashlib.sha256(raw).digest()).decode()
        self.code[sha] = raw
        return sha, len(raw)

    @classmethod
    def _check_config(cls, p: dict, creating: bool = True):
        """The configuration checks of CreateFunction and UpdateFunctionConfiguration, in the order Lambda makes them."""
        cls._check_fields(p)
        cls._check_runtime(p, creating)
        cls._check_logs_and_environment(p)

    @staticmethod
    def _check_fields(p: dict):
        """Lengths, enums, patterns and limits of single fields."""
        if len(p.get("Handler", "")) > 128:
            raise constraint(p["Handler"], "handler", "Member must have length less than or equal to 128")
        if len(p.get("Description", "")) > 256:
            raise constraint(p["Description"], "description", "Member must have length less than or equal to 256")
        archs = p.get("Architectures")
        if archs is not None:
            shown = "[" + ", ".join(archs) + "]"
            if len(archs) > 1:
                raise constraint(shown, "architectures", "Member must have length less than or equal to 1")
            if any(a not in ("x86_64", "arm64") for a in archs):
                raise constraint(shown, "architectures", "Member must satisfy constraint: [Member must satisfy enum "
                                                         "value set: [x86_64, arm64], Member must not be null]")
        size = (p.get("EphemeralStorage") or {}).get("Size")
        if size is not None and size > 10240:
            raise LambdaError("ValidationException", "'EphemeralStorage.Size' value failed to satisfy constraint: Member "
                                                     "must have value less than or equal to 10240")
        variables = (p.get("Environment") or {}).get("Variables") or {}
        if any(not re.fullmatch(r"[a-zA-Z]([a-zA-Z0-9_])+", k) for k in variables):
            raise LambdaError("ValidationException", "1 validation error detected: Value at 'environment.variables' "
                              "failed to satisfy constraint: Map keys must satisfy constraint: [Member must satisfy "
                              "regular expression pattern: [a-zA-Z]([a-zA-Z0-9_])+]")
        if "Handler" in p and not re.fullmatch(r"[^\s]+", p["Handler"]):
            raise LambdaError("ValidationException", f"1 validation error detected: Value '{p['Handler']}' at 'handler' "
                              "failed to satisfy constraint: Member must satisfy regular expression pattern: [^\\s]+")
        if p.get("MemorySize", 128) > 10240:
            raise LambdaError("ValidationException", "'MemorySize' value failed to satisfy constraint: Member must have "
                                                     "value less than or equal to 10240")

    @staticmethod
    def _check_runtime(p: dict, creating: bool):
        """Runtime and Handler: required to create a zip function; a retired or unknown runtime is refused."""
        runtime = p.get("Runtime")
        if creating and runtime is None and p.get("PackageType", "Zip") == "Zip":
            raise invalid("Value 'runtime' is required, none supplied")
        if creating and not p.get("Handler") and p.get("PackageType", "Zip") == "Zip":
            raise invalid("Runtime and Handler are mandatory parameters for functions created with deployment packages.")
        if runtime in RETIRED and not creating:
            pass                                          # an update may still name a deprecated runtime (recorded)
        elif runtime in RETIRED:
            raise invalid(f"The runtime parameter of {runtime} is no longer supported for creating or updating AWS "
                          "Lambda functions. We recommend you use a supported runtime while creating or updating "
                          "functions.")
        if runtime is not None and runtime not in RUNTIMES and runtime not in RETIRED:
            if runtime in OTHER_RUNTIMES:
                raise NotSimulated(f"lambda runtime {runtime!r} is not simulated: only Python runtimes run here")
            raise constraint(runtime, "runtime", "Member must satisfy enum value set: ["
                             + ", ".join(sorted(RUNTIMES | OTHER_RUNTIMES)) + "]")

    @staticmethod
    def _check_logs_and_environment(p: dict):
        """Log levels need the JSON log format; environment variables: no reserved key, at most 4 KB."""
        logging_ = p.get("LoggingConfig") or {}
        if logging_.get("LogFormat") == "Text" and (logging_.get("ApplicationLogLevel") or logging_.get("SystemLogLevel")):
            raise invalid('LogLevel is not supported when LogFormat is set to "Text". Remove LogLevel from your request or '
                          'change the LogFormat to "JSON" and try again.')
        variables = (p.get("Environment") or {}).get("Variables") or {}
        bad = [k for k in variables if k in RESERVED_ENV]
        if bad:
            raise invalid("Lambda was unable to configure your environment variables because the environment variables "
                          "you have provided contains reserved keys that are currently not supported for modification. "
                          "Reserved keys used in this request: " + ", ".join(bad))
        measured = len(json.dumps(variables, separators=(",", ":")).encode()) if variables else 0
        if measured > 4096:
            raise invalid("Lambda was unable to configure your environment variables because the environment variables "
                          f"you have provided exceeded the 4KB limit. Measured size: {measured} bytes")

    # -- functions
    def op_CreateFunction(self, p):
        if not re.fullmatch(NAME_PATTERN, p["FunctionName"]):
            raise constraint(p["FunctionName"], "functionName", "Member must satisfy regular expression pattern: "
                             + NAME_PATTERN)
        name, _ = self._split(p["FunctionName"])
        if len(name) > 64:
            raise invalid(f"1 validation error detected: Value '{name}' at 'functionName' failed to satisfy constraint: "
                          "Member must have length less than or equal to 64")
        check_tags(p.get("Tags") or {})
        if p.get("PackageType", "Zip") != "Zip":
            raise NotSimulated("lambda.CreateFunction with container images is not simulated")
        self._check_config(p)
        layers = self._layers_for(p["Layers"]) if p.get("Layers") else None
        role = p["Role"].split(":")
        if len(role) > 4 and role[4] != ACCOUNT:
            raise LambdaError("AccessDeniedException", "Cross-account pass role is not allowed.", 403)
        code = p.get("Code") or {}
        if "ZipFile" not in code:
            if code.get("ImageUri"):
                raise NotSimulated("lambda.CreateFunction with a container image is not simulated")
            if not code:
                raise invalid("Please provide a source for function code.")
            code = {"ZipFile": self._code_from_s3(code)}
        sha, size = self._store_code(code["ZipFile"])
        if name in self.functions:
            raise LambdaError("ResourceConflictException", f"Function already exist: {name}", 409)
        fn = Function(name)
        fn.next_version = self.retired.get(name, 1)
        c = {"FunctionName": name, "FunctionArn": "", "Runtime": p.get("Runtime", "python" + self.version), "Role": p["Role"],
             "Handler": p.get("Handler", ""), "CodeSize": size, "Description": p.get("Description", ""),
             "Timeout": p.get("Timeout", 3), "MemorySize": p.get("MemorySize", 128), "LastModified": self._now(),
             "CodeSha256": sha, "Version": "$LATEST"}
        if (p.get("Environment") or {}).get("Variables"):
            c["Environment"] = {"Variables": dict(p["Environment"]["Variables"])}
        self._set_layers(c, layers)
        c.update({"TracingConfig": {"Mode": (p.get("TracingConfig") or {}).get("Mode", "PassThrough")},
                  "RevisionId": str(uuid.uuid4()), "State": "Pending", "StateReason": "The function is being created.",
                  "StateReasonCode": "Creating", "PackageType": "Zip",
                  "Architectures": list(p.get("Architectures") or ["x86_64"]),
                  "EphemeralStorage": {"Size": (p.get("EphemeralStorage") or {}).get("Size", 512)},
                  "SnapStart": {"ApplyOn": "None", "OptimizationStatus": "Off"},
                  "RuntimeVersionConfig": {"RuntimeVersionArn": f"arn:aws:lambda:{self.region}::runtime:simulated"},
                  "LoggingConfig": _logging(p.get("LoggingConfig"), name), "_pending": True})
        fn.latest = c
        fn.tags = dict(p.get("Tags") or {})
        self.functions[name] = fn
        if p.get("Publish"):
            v = self._publish(fn, pending=True)
            return self._view(fn, v, None)
        return self._view(fn, c, None)

    @staticmethod
    def _set_layers(c: dict, layers: Optional[list]):
        """The Layers a configuration shows, and the code of each (by CodeSha256) for its /opt; none removes them."""
        c.pop("Layers", None)
        c.pop("_layers", None)
        if layers:
            c["Layers"] = [{"Arn": x["Arn"], "CodeSize": x["CodeSize"]} for x in layers]
            c["_layers"] = [x["_sha"] for x in layers]

    def _publish(self, fn: Function, pending: bool = False, description: Optional[str] = None) -> dict:
        v = copy.deepcopy(fn.latest)
        v["Version"] = str(fn.next_version)
        fn.next_version += 1
        v["RevisionId"] = str(uuid.uuid4())
        if description is not None:
            v["Description"] = description
        for k in (*REASONS, "_pending"):
            v.pop(k, None)
        if pending:
            v.update(State="Pending", StateReason="The function is being created.", StateReasonCode="Creating",
                     _pending=True)
            v.pop("LastUpdateStatus", None)
        else:
            v.update(State="Active", LastUpdateStatus="Successful")
        v["_basis"] = fn.changes
        fn.versions[v["Version"]] = v
        return v

    @staticmethod
    def _basis(c: dict) -> str:
        skip = ("RevisionId", "LastModified", "State", "LastUpdateStatus", *REASONS, "Version")
        return json.dumps({k: v for k, v in c.items() if k not in skip and not k.startswith("_")}, sort_keys=True)

    def op_GetFunction(self, p):
        fn, q = self._find(p)
        c, _, used = self._config(fn, q)
        out = {"Configuration": self._view(fn, c, used), "Code": {"RepositoryType": "S3",
                                                                   "Location": "https://simulated.invalid/code"}}
        if q is None:                       # tags and reserved concurrency belong to the function, not to a version
            if fn.tags:
                out["Tags"] = dict(fn.tags)
            if fn.concurrency is not None:
                out["Concurrency"] = {"ReservedConcurrentExecutions": fn.concurrency}
        return out

    def op_GetFunctionConfiguration(self, p):
        fn, q = self._find(p)
        c, _, used = self._config(fn, q)
        return self._view(fn, c, used)

    def _updatable(self, p: dict) -> tuple:
        fn, q = self._find(p)
        if q not in (None, "$LATEST"):
            raise invalid("This API only supports unqualified ARN or $LATEST.")
        if p.get("RevisionId") and p["RevisionId"] != fn.latest["RevisionId"]:
            raise LambdaError("PreconditionFailedException", "The Revision Id provided does not match the latest "
                              "Revision Id. Call the GetFunction/GetAlias API to retrieve the latest Revision Id", 412)
        fn.changes += 1
        return fn, q

    @staticmethod
    def _touch(c: dict):
        c["_generation"] = c.get("_generation", 0) + 1         # a new execution environment from now on
        c.update(RevisionId=str(uuid.uuid4()), State="Active", LastUpdateStatus="InProgress",
                 LastUpdateStatusReason="The function is being created.", LastUpdateStatusReasonCode="Creating",
                 _pending=True)

    def op_UpdateFunctionConfiguration(self, p):
        try:
            self._check_config(p, creating=False)
        except LambdaError as e:          # a missing function comes before the reserved-variable check (recorded)
            if "reserved keys" in str(e) and self._split(p["FunctionName"])[0] not in self.functions:
                self._updatable(p)            # raises the not-found error; an existing function keeps this error
            raise
        fn, asked = self._updatable(p)                        # a missing function is reported before the layers
        layers = self._layers_for(p["Layers"]) if p.get("Layers") else None
        c = fn.latest
        if "Layers" in p:
            self._set_layers(c, layers)
        for k in ("Runtime", "Role", "Handler", "Description", "Timeout", "MemorySize"):
            if k in p:
                c[k] = p[k]
        if p.get("LoggingConfig") is not None:                # the given parts replace those of the function's config
            merged = {**{k: v for k, v in (c.get("LoggingConfig") or {}).items() if k != "LogGroup"}, **p["LoggingConfig"]}
            if merged.get("LogFormat") == "Text":
                merged.pop("ApplicationLogLevel", None)
                merged.pop("SystemLogLevel", None)
            c["LoggingConfig"] = _logging(merged, c["FunctionName"])
        if "Variables" in (p.get("Environment") or {}):      # an Environment without Variables changes nothing
            variables = p["Environment"]["Variables"]
            if variables:
                c["Environment"] = {"Variables": dict(variables)}
            else:
                c.pop("Environment", None)
        if (p.get("EphemeralStorage") or {}).get("Size"):
            c["EphemeralStorage"] = {"Size": p["EphemeralStorage"]["Size"]}
        if (p.get("TracingConfig") or {}).get("Mode"):
            c["TracingConfig"] = {"Mode": p["TracingConfig"]["Mode"]}
        c["LastModified"] = self._now()
        self._touch(c)
        return self._view(fn, c, asked)

    def op_UpdateFunctionCode(self, p):
        if p.get("DryRun") and p.get("Publish"):
            raise invalid("Publish and DryRun are mutually exclusive parameters. Please provide only one of the two "
                          "parameters and try again.")
        if "ZipFile" not in p:                  # read before anything changes: a failed read leaves the function as it was
            if p.get("ImageUri"):
                raise NotSimulated("lambda.UpdateFunctionCode with a container image is not simulated")
            if not p.get("S3Bucket") and not p.get("S3Key"):
                raise invalid("Please provide a source for function code.")
            p = {**p, "ZipFile": self._code_from_s3(p)}
        self._check_fields(p)
        fn, asked = self._updatable({k: v for k, v in p.items() if not (k == "RevisionId" and p.get("DryRun"))})
        sha, size = self._store_code(p["ZipFile"])
        if p.get("DryRun"):
            fn.changes -= 1
            # a dry run answers as a function being restored, in every recording
            return self._view(fn, {**fn.latest, "CodeSha256": sha, "CodeSize": size, "State": "Pending",
                                   "StateReason": "The function is being restored.", "StateReasonCode": "Restoring",
                                   "LastUpdateStatus": "Successful"}, asked)
        c = fn.latest
        c.update(CodeSha256=sha, CodeSize=size, LastModified=self._now())
        if p.get("Architectures"):
            c["Architectures"] = list(p["Architectures"])
        self._touch(c)
        if p.get("Publish"):
            v = self._publish(fn, pending=True)
            v["_keep_revision"] = True
            return self._view(fn, v, v["Version"])
        return self._view(fn, c, asked)

    def op_DeleteFunction(self, p):
        if p.get("Qualifier") == "$LATEST" or str(p["FunctionName"]).endswith(":$LATEST"):
            raise invalid("$LATEST version cannot be deleted without deleting the function.")
        fn, q = self._find(p)
        if q == "$LATEST":
            raise invalid("$LATEST version cannot be deleted without deleting the function.")
        if q is None:
            self.retired[fn.name] = fn.next_version         # a new function of this name goes on numbering from here
            del self.functions[fn.name]
            return {"StatusCode": 204}
        if q in fn.aliases:
            raise invalid("Deletion of aliases is not currently supported.")
        if q in fn.versions:
            used = sorted(a for a, v in fn.aliases.items() if v["FunctionVersion"] == q
                          or q in ((v.get("RoutingConfig") or {}).get("AdditionalVersionWeights") or {}))
            if used:
                raise LambdaError("ResourceConflictException", "Unable to delete version because the following aliases "
                                  f"reference it: [{', '.join(used)}]", 409)
            del fn.versions[q]
        return {"StatusCode": 204}

    def op_ListFunctions(self, p):
        rows = []
        for _, fn in sorted(self.functions.items()):
            if p.get("FunctionVersion") == "ALL":
                rows += self._versions_of(fn)
            else:
                rows.append(self._view(fn, fn.latest, None, listing=True))
        return self._paged(rows, p, "Functions")

    # -- versions and aliases
    def op_PublishVersion(self, p):
        fn, _ = self._find(p)
        latest = fn.latest
        if len(p.get("Description") or "") > 256:
            raise constraint(p["Description"], "description", "Member must have length less than or equal to 256")
        if p.get("RevisionId") and p["RevisionId"] != latest["RevisionId"]:
            raise LambdaError("PreconditionFailedException", "The Revision Id provided does not match the latest "
                              "Revision Id. Call the GetFunction/GetAlias API to retrieve the latest Revision Id", 412)
        if p.get("CodeSha256") and p["CodeSha256"] != latest["CodeSha256"]:
            raise invalid(f"CodeSHA256 ({p['CodeSha256']}) is different from current CodeSHA256 in $LATEST "
                          f"({latest['CodeSha256']}). Please try again with the CodeSHA256 in $LATEST.")
        if fn.versions:
            last = fn.versions[max(fn.versions, key=int)]
            if last.get("_basis") == fn.changes:      # no update since the last version: that version again
                return self._view(fn, last, last["Version"])
        v = self._publish(fn, description=p.get("Description"))
        return self._view(fn, v, v["Version"])

    def _versions_of(self, fn: Function) -> list:
        return [self._view(fn, fn.latest, "$LATEST", listing=True),
                *(self._view(fn, fn.versions[k], k, listing=True) for k in sorted(fn.versions, key=int))]

    def op_ListVersionsByFunction(self, p):
        fn, _ = self._find(p)
        return self._paged(self._versions_of(fn), p, "Versions")

    @staticmethod
    def _paged(rows: list, p: dict, key: str) -> dict:
        start = int(p["Marker"][4:]) if str(p.get("Marker") or "").startswith("sim-") else 0
        size = p.get("MaxItems") or len(rows) or 1
        out = {key: rows[start:start + size]}
        if start + size < len(rows):
            out = {"NextMarker": f"sim-{start + size}", **out}
        return out

    def _alias_view(self, fn: Function, a: dict) -> dict:
        out = {"AliasArn": self._arn(fn.name, a["Name"]), "Name": a["Name"], "FunctionVersion": a["FunctionVersion"],
               "Description": a["Description"]}
        if a.get("RoutingConfig"):
            out["RoutingConfig"] = copy.deepcopy(a["RoutingConfig"])
        out["RevisionId"] = a["RevisionId"]
        return out

    def _check_version(self, fn: Function, version: str):
        if version != "$LATEST" and version not in fn.versions:
            raise not_found("Function not found: " + self._arn(fn.name, version))

    def _check_routing(self, fn: Function, version: str, routing):
        weights = (routing or {}).get("AdditionalVersionWeights") or {}
        if not weights:
            return
        shown = "{" + ", ".join(f"{k}={v}" for k, v in weights.items()) + "}"
        field = "routingConfig.additionalVersionWeights"
        if any(not re.fullmatch(r"[0-9]+", k) for k in weights):
            raise constraint(shown, field, "Map keys must satisfy constraint: [Member must have length less than or "
                             "equal to 1024, Member must have length greater than or equal to 1, Member must satisfy "
                             "regular expression pattern: [0-9]+]")
        if any(not 0.0 <= w <= 1.0 for w in weights.values()):
            raise constraint(shown, field, "Map value must satisfy constraint: [Member must have value less than or "
                             "equal to 1.0, Member must have value greater than or equal to 0.0, Member must not be null]")
        if version == "$LATEST":
            raise invalid("$LATEST is not supported for an alias pointing to more than 1 version")
        if len(weights) > 1:
            raise invalid("Number of items in AdditionalVersionWeights cannot be greater than 1")
        (other, _), = weights.items()
        if other == version:
            raise invalid(f"Invalid function version {other}. Function version {other} is already included in routing "
                          "configuration.")
        self._check_version(fn, other)

    @staticmethod
    def _alias_name(name: str):
        if not ALIAS_NAME.fullmatch(name):
            raise LambdaError("ValidationException", f"1 validation error detected: Value '{name}' at 'name' failed to "
                              "satisfy constraint: Member must satisfy regular expression pattern: "
                              "(?!^[0-9]+$)([a-zA-Z0-9-_]+)")
        if len(name) > 128:
            raise constraint(name, "name", "Member must have length less than or equal to 128")

    def op_CreateAlias(self, p):
        name = p["Name"]
        self._alias_name(name)
        fn, _ = self._find(p, implied=p["FunctionVersion"])
        self._check_version(fn, p["FunctionVersion"])
        if name in fn.aliases:
            raise LambdaError("ResourceConflictException", "Alias already exists: " + self._arn(fn.name, name), 409)
        self._check_version(fn, p["FunctionVersion"])
        self._check_routing(fn, p["FunctionVersion"], p.get("RoutingConfig"))
        fn.aliases[name] = {"Name": name, "FunctionVersion": p["FunctionVersion"], "Description": p.get("Description", ""),
                            "RoutingConfig": copy.deepcopy(p.get("RoutingConfig")), "RevisionId": str(uuid.uuid4())}
        return self._alias_view(fn, fn.aliases[name])

    def op_GetAlias(self, p):
        self._alias_name(p["Name"])
        name, _ = self._split(p["FunctionName"])
        if name not in self.functions:
            raise not_found("Cannot find alias arn: " + self._arn(name, p["Name"]))
        fn, _ = self._find(p)
        if p["Name"] not in fn.aliases:
            raise not_found("Cannot find alias arn: " + self._arn(fn.name, p["Name"]))
        return self._alias_view(fn, fn.aliases[p["Name"]])

    def op_UpdateAlias(self, p):
        self._alias_name(p["Name"])
        fn, _ = self._find(p)
        a = fn.aliases.get(p["Name"])
        if a is None:
            raise not_found("Alias not found: " + self._arn(fn.name, p["Name"]))
        version = p.get("FunctionVersion", a["FunctionVersion"])
        self._check_version(fn, version)
        if p.get("RevisionId") and p["RevisionId"] != a["RevisionId"]:
            raise LambdaError("PreconditionFailedException", "The Revision Id provided does not match the latest "
                              "Revision Id. Call the GetFunction/GetAlias API to retrieve the latest Revision Id", 412)
        self._check_routing(fn, version, p.get("RoutingConfig", a.get("RoutingConfig")))
        if "FunctionVersion" in p:
            a["FunctionVersion"] = p["FunctionVersion"]
        if "Description" in p:
            a["Description"] = p["Description"]
        if "RoutingConfig" in p:
            a["RoutingConfig"] = copy.deepcopy(p["RoutingConfig"])
            if not (a["RoutingConfig"] or {}).get("AdditionalVersionWeights"):
                a["RoutingConfig"] = None
        a["RevisionId"] = str(uuid.uuid4())
        return self._alias_view(fn, a)

    def op_DeleteAlias(self, p):
        self._alias_name(p["Name"])
        name, _ = self._split(p["FunctionName"])
        if name in self.functions:           # deleting an alias of a function that is not there succeeds too
            self.functions[name].aliases.pop(p["Name"], None)
        return {}

    def op_ListAliases(self, p):
        fn, _ = self._find(p)
        want = p.get("FunctionVersion")
        return self._paged([self._alias_view(fn, a) for _, a in sorted(fn.aliases.items())
                            if want is None or a["FunctionVersion"] == want], p, "Aliases")

    # -- concurrency and tags
    def op_PutFunctionConcurrency(self, p):
        fn, q = self._find(p)
        if q is not None:
            raise invalid(ONLY_FUNCTIONS)
        fn.concurrency = p["ReservedConcurrentExecutions"]
        fn.latest["RevisionId"] = str(uuid.uuid4())
        return {"ReservedConcurrentExecutions": fn.concurrency}

    def op_GetFunctionConcurrency(self, p):
        fn, q = self._find(p)
        if q is not None:
            raise invalid(ONLY_FUNCTIONS)
        return {} if fn.concurrency is None else {"ReservedConcurrentExecutions": fn.concurrency}

    def op_DeleteFunctionConcurrency(self, p):
        fn, q = self._find(p)
        if q is not None:
            raise invalid(ONLY_FUNCTIONS)
        if fn.concurrency is not None:
            fn.latest["RevisionId"] = str(uuid.uuid4())
        fn.concurrency = None
        return {}

    def _tagged(self, p: dict) -> Function:
        arn = p["Resource"]
        if not re.fullmatch(r"arn:(aws[a-zA-Z-]*):lambda:[a-z0-9-]+:\d{12}:function:[a-zA-Z0-9-_]+(:(\$LATEST|[a-zA-Z0-9-_]+))?", arn):
            raise constraint(arn, "resource", "Member must satisfy regular expression pattern: "
                             "arn:(aws[a-zA-Z-]*):lambda:(eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\\d{1}:\\d{12}:"
                             "(function:[a-zA-Z0-9-_]+(:(\\$LATEST|[a-zA-Z0-9-_]+))?|layer:([a-zA-Z0-9-_]+)|"
                             "code-signing-config:csc-[a-z0-9]{17}|event-source-mapping:[a-fA-F0-9-]{36})")
        fn, q = self._find(p, "Resource")
        if q is not None:
            raise invalid("Tags on function aliases and versions are not supported. Please specify a function ARN.")
        return fn

    def op_ListTags(self, p):
        return {"Tags": dict(self._tagged(p).tags)}

    def op_TagResource(self, p):
        fn = self._tagged(p)
        if not p["Tags"]:
            raise invalid("An error occurred and the request cannot be processed.")
        check_tags(p["Tags"], len(set(fn.tags) - set(p["Tags"])))
        fn.tags.update(p["Tags"])
        return {}

    def op_UntagResource(self, p):
        if not p.get("TagKeys"):
            raise LambdaError("ValidationException", "1 validation error detected: Value null at 'tagKeys' failed to "
                                                     "satisfy constraint: Member must not be null")
        fn = self._tagged(p)
        for k in p["TagKeys"]:
            fn.tags.pop(k, None)
        return {}

    # -- invoke
    def _interpreter(self, runtime: str) -> str:
        if self.python != sys.executable:          # an interpreter given by the caller runs every function
            return self.python
        if runtime == f"python{sys.version_info[0]}.{sys.version_info[1]}" and not sys.prefix.startswith("/opt/"):
            return self.python                     # the caller's own interpreter, with its packages; not one under
            #                                        /opt, which is where Lambda mounts layers (its paths would show)
        if runtime not in self._pythons:
            self._pythons[runtime] = find_python(runtime, self.python)
        return self._pythons[runtime]

    def _code_dir(self, sha: str) -> str:
        if sha not in self._dirs:
            d = tempfile.mkdtemp(prefix="lambda-simulator-")
            with zipfile.ZipFile(io.BytesIO(self.code[sha])) as z:
                z.extractall(d)
            self._dirs[sha] = d
        return self._dirs[sha]

    def op_Invoke(self, p):
        raw = p.get("Payload")
        if hasattr(raw, "read"):
            raw = raw.read()
        raw = raw.encode() if isinstance(raw, str) else bytes(raw or b"")
        kind = p.get("InvocationType", "RequestResponse")
        # the request itself is checked before the function is looked for: size, then JSON, then the client context
        limit = 1048576 if kind == "Event" else 6291456
        if len(raw) > limit:
            raise LambdaError("RequestEntityTooLargeException", f"{len(raw)} byte payload is too large for the {kind} "
                              f"invocation type (limit {limit} bytes)", 413)
        if raw:
            problem = payload_check.check(raw)
            if problem is not None:
                raise LambdaError("InvalidRequestContentException", "Could not parse request body into json: Could not "
                                  f"parse payload into json: {problem}")
        client_context = p.get("ClientContext")
        if client_context is not None and kind != "DryRun":
            try:
                if not isinstance(json.loads(base64.b64decode(client_context, validate=True)), dict):
                    raise ValueError
            except ValueError:
                raise LambdaError("InvalidRequestContentException", "Client context must be a valid Base64-encoded JSON "
                                                                    "object.") from None
        fn, q = self._find(p, implied="$LATEST")
        c, version = self._routed(fn, q)
        if kind == "DryRun":
            return {"StatusCode": 204, "Payload": _Body(b""), "_status": 204}
        if kind == "Event":                 # accepted and queued, also when the function may not run now
            if fn.concurrency == 0:
                self.invocations.append({"FunctionName": fn.name, "Version": version, "InvocationType": kind,
                                         "throttled": True, "error": True, "payload": b"", "log": "", "request_id": ""})
            elif self.depth:
                self.later.append((self.region, fn, c, version, q, raw))
            else:
                self._run_async(fn, c, version, q, raw)
            return {"StatusCode": 202, "Payload": _Body(b""), "_status": 202}
        if fn.concurrency == 0:
            raise LambdaError("TooManyRequestsException", "Rate Exceeded.", 429)
        self._client_context = client_context
        result = self._run(fn, c, version, raw, self._arn(fn.name, q))
        self._client_context = None
        self.invocations.append({"FunctionName": fn.name, "Version": version, "InvocationType": kind, **result})
        out = {"StatusCode": 200}
        if result["error"]:
            out["FunctionError"] = "Unhandled"
        if p.get("LogType") == "Tail":
            out["LogResult"] = base64.b64encode(result["log"].encode()[-4096:]).decode()
        out["ExecutedVersion"] = version
        out["Payload"] = _Body(result["payload"])
        return out

    def _sandbox(self, fn: Function, c: dict, version: str) -> "Sandbox":
        """The execution environment of a version: kept between invocations, so module state and /tmp stay, as on real
        Lambda. A change of code or configuration retires it; a timeout or a crash ends its process but keeps /tmp."""
        key = (fn.name, version, c.get("_generation", 0))
        box = self._sandboxes.get(key)
        if box is None:
            for old in [k for k in self._sandboxes if k[:2] == key[:2]]:
                self._sandboxes.pop(old).close()
            box = self._sandboxes[key] = Sandbox()
        return box

    def _run_later(self):
        """Event invocations made by a handler run when that handler has returned."""
        if self.depth:
            return
        for _ in range(CHAIN):
            if not self.later:
                return
            region, *invocation = self.later.pop(0)
            self.region = region
            self._run_async(*invocation)
        self.later = []
        raise NotSimulated(f"one call led to more than {CHAIN} Event invocations. Lambda stops such loops for some services; "
                           "that is not simulated")

    def _boto3_dir(self) -> str:
        """A folder with the boto3 of this process, for a handler whose own Python has none; Lambda's runtime ships it."""
        if "boto3" not in self._dirs:
            d = self._dirs["boto3"] = tempfile.mkdtemp(prefix="lambda-simulator-boto3-")
            for name in BOTO3:
                spec = importlib.util.find_spec(name)
                if spec is not None:
                    source = spec.submodule_search_locations[0] if spec.submodule_search_locations else spec.origin
                    os.symlink(source, os.path.join(d, os.path.basename(source)))
        return self._dirs["boto3"]

    def _environment(self, fn: Function, c: dict, version: str, box: "Sandbox") -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "_"))}
        # what the Lambda runtime sets for every function (values that describe AWS's own machine are placeholders)
        env.update({"LANG": "en_US.UTF-8", "TZ": ":UTC", "LAMBDA_RUNTIME_DIR": "/var/runtime",
                    "AWS_LAMBDA_INITIALIZATION_TYPE": "on-demand", "AWS_LAMBDA_RUNTIME_API": "127.0.0.1:9001",
                    "AWS_ACCESS_KEY_ID": "simulated", "AWS_SECRET_ACCESS_KEY": "simulated", "AWS_SESSION_TOKEN": "simulated",
                    "AWS_XRAY_CONTEXT_MISSING": "LOG_ERROR", "AWS_XRAY_DAEMON_ADDRESS": "169.254.79.129:2000",
                    "_AWS_XRAY_DAEMON_ADDRESS": "169.254.79.129", "_AWS_XRAY_DAEMON_PORT": "2000",
                    "AWS_LAMBDA_METADATA_API": "127.0.0.1:9001", "AWS_LAMBDA_METADATA_TOKEN": "simulated",
                    "AWS_LAMBDA_TLS_PROFILE": "default",
                    "_X_AMZN_TRACE_ID": f"Root=1-{uuid.uuid4().hex[:8]}-{uuid.uuid4().hex[:24]};Parent={uuid.uuid4().hex[:16]};Sampled=0",
                    "LD_LIBRARY_PATH": os.environ.get("LD_LIBRARY_PATH", "/var/lang/lib:/lib64:/usr/lib64"),
                    "PYTHONPATH": os.pathsep.join(x for x in (os.environ.get("PYTHONPATH"), "/var/runtime") if x)})
        env.update({k: str(v) for k, v in ((c.get("Environment") or {}).get("Variables") or {}).items()})
        if c.get("_layers"):                     # the layers, unpacked into one /opt in their order, as Lambda does
            opt = os.path.join(box.work, "opt")
            shutil.rmtree(opt, ignore_errors=True)
            for sha in c["_layers"]:
                shutil.copytree(self._code_dir(sha), opt, dirs_exist_ok=True)
            env["_SIM_OPT"] = opt
        env.update({"AWS_REGION": self.region, "AWS_DEFAULT_REGION": self.region, "AWS_LAMBDA_FUNCTION_NAME": fn.name,
                    "AWS_LAMBDA_FUNCTION_VERSION": version, "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": str(c["MemorySize"]),
                    "AWS_LAMBDA_LOG_GROUP_NAME": f"/aws/lambda/{fn.name}",
                    "AWS_LAMBDA_LOG_STREAM_NAME": datetime.date.today().strftime("%Y/%m/%d") + f"/[{version}]simulated",
                    "AWS_EXECUTION_ENV": "AWS_Lambda_" + c["Runtime"], "_HANDLER": c["Handler"],
                    "LAMBDA_TASK_ROOT": "/var/task", "PYTHONDONTWRITEBYTECODE": "1"})
        env["_SIM_TMP"] = box.tmp
        if self.services:
            env.update(_SIM_SERVICES=",".join(self.services), _SIM_BOTO3=self._boto3_dir())
        return env

    def _run(self, fn: Function, c: dict, version: str, raw: bytes, invoked_arn: str) -> dict:
        request_id = str(uuid.uuid4())
        box = self._sandbox(fn, c, version)
        if box.busy:
            raise NotSimulated(f"{fn.name} was invoked while it was running (by itself, or by a function it invoked): one "
                               "execution environment runs one invocation here. InvocationType='Event' works")
        if box.proc is None or box.proc.poll() is not None:
            box.start(self._interpreter(c["Runtime"]), BOOTSTRAP, self._code_dir(c["CodeSha256"]), c["Handler"], self._environment(fn, c, version, box))
        log = f"START RequestId: {request_id} Version: {version}\n"
        timed_out = {"errorType": "Sandbox.Timedout", "errorMessage": f"RequestId: {request_id} Error: Task timed out "
                                                                         f"after {c['Timeout']:.2f} seconds"}
        around = self.region, getattr(self, "_client_context", None)        # a call the handler makes may change them
        self.depth, box.busy = self.depth + 1, True
        try:
            outcome, output = box.call({"payload": base64.b64encode(raw).decode(), "request_id": request_id,
                                        "invoked_arn": invoked_arn, "timeout": c["Timeout"],
                                        "client_context": getattr(self, "_client_context", None) or ""}, c["Timeout"] + 10)
        except NoSimulator as e:
            raise NotSimulated(f"{e}. Start one before the function runs, or take the service out of handler_services") from None
        finally:
            self.depth, box.busy = self.depth - 1, False
            self.region, self._client_context = around
            if not self.depth and sys.exc_info()[0] is not None:
                self.later = []
        log += output
        if outcome is None:            # the process ended without an answer (sys.exit, a signal, a crash of the interpreter)
            code = box.proc.returncode if box.proc is not None else -9
            if code == "hung":
                payload = json.dumps(timed_out, separators=(",", ":"))
            else:
                why = "Runtime exited without providing a reason" if code == 0 else "Runtime exited with error: " + (
                    {2: "signal: interrupt", 9: "signal: killed", 15: "signal: terminated",
                     11: "signal: segmentation fault"}.get(-code, f"signal: {-code}") if code < 0 else f"exit status {code}")
                payload = json.dumps({"errorType": "Runtime.ExitError", "errorMessage": f"RequestId: {request_id} Error: "
                                      f"{why}"}, separators=(",", ":"))
            return {"error": True, "payload": payload.encode(), "log": log + self._report(request_id, c), "request_id": request_id}
        value = outcome["value"]
        if outcome["kind"] == "timeout":
            payload = json.dumps(timed_out, separators=(",", ":"))
            return {"error": True, "payload": payload.encode(), "log": log + self._report(request_id, c), "request_id": request_id}
        if outcome["kind"] == "ok":
            payload, error = value.encode(), False
        elif outcome["kind"] == "bytes":        # real Lambda sends returned bytes as they are
            payload, error = base64.b64decode(value), False
        else:
            if outcome["kind"] == "request":
                value = {"errorMessage": value, "errorType": "Runtime.UnmarshalError", "requestId": request_id,
                         "stackTrace": []}
            payload = json.dumps(value, ensure_ascii=c["Runtime"] == "python3.11").encode()   # 3.11 escapes
            error = True
        if len(payload) > 6291556:
            payload = json.dumps({"errorMessage": "Response payload size exceeded maximum allowed payload size (6291556 "
                                  "bytes).", "errorType": "Function.ResponseSizeTooLarge"}, indent=2).encode()
            error = True
        return {"error": error, "payload": payload, "log": log + self._report(request_id, c), "request_id": request_id}

    @staticmethod
    def _report(request_id: str, c: dict) -> str:
        return (f"END RequestId: {request_id}\nREPORT RequestId: {request_id}\tDuration: 1.00 ms\tBilled Duration: 1 ms\t"
                f"Memory Size: {c['MemorySize']} MB\tMax Memory Used: 0 MB\t\n")


class Sandbox:
    """A child process that keeps the function loaded between invocations, with a /tmp of its own."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="lambda-simulator-tmp-")
        self.work = tempfile.mkdtemp(prefix="lambda-simulator-io-")
        self.proc = None
        self.done = None
        self.busy = False                  # while its handler runs

    def start(self, python: str, bootstrap: str, code: str, handler: str, env: dict):
        read, write = os.pipe()
        self.proc = subprocess.Popen([python, bootstrap, code, handler, str(write)], stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, pass_fds=(write,))
        os.close(write)
        if self.done is not None:
            os.close(self.done)
        self.done = read

    def call(self, request: dict, limit: float) -> tuple:
        """(outcome or None when the process ended without one, the invocation's output)."""
        import select
        request = {**request, "result": os.path.join(self.work, "result.json"), "log": os.path.join(self.work, "log.txt")}
        for path in (request["result"], request["log"]):
            if os.path.exists(path):
                os.unlink(path)
        try:
            self.proc.stdin.write((json.dumps(request) + "\n").encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        end, read, signal = time.monotonic() + limit, b"", None
        clients: dict = {}                    # for the boto3 calls of this invocation
        while signal is None:                 # lines from the child: boto3 calls to answer, then that it is done
            ready, _, _ = select.select([self.done], [], [], max(0.0, end - time.monotonic()))
            part = os.read(self.done, 1 << 16) if ready else b""
            if not part:
                break
            *lines, read = (read + part).split(b"\n")
            for line in lines:
                if line.startswith(b"call "):
                    self._answer(line[5:], clients)
                else:
                    signal = line
        output = Path(request["log"]).read_text(errors="replace") if os.path.exists(request["log"]) else ""
        if not signal:                        # the process ended (or hangs: it is stopped) without an answer
            if not ready:
                self.proc.kill()
                self.proc.wait()
                self.proc.returncode = "hung"
            else:
                self.proc.wait()
            return None, output
        outcome = json.loads(Path(request["result"]).read_text(encoding="utf-8"))
        if outcome["kind"] in ("timeout", "init"):         # the runtime process is gone; /tmp stays
            self.proc.wait()
        return outcome, output

    def _answer(self, request: bytes, clients: dict):
        """Make the boto3 call a handler asked for and give it the answer. When that is not possible the handler is stopped:
        the error is for the test, and must not be lost in an `except` of the handler."""
        try:
            answer = perform(request.decode(), clients)
        except BaseException:
            self.proc.kill()
            self.proc.wait()
            raise
        try:
            self.proc.stdin.write(answer.encode() + b"\n")
            self.proc.stdin.flush()
        except OSError:                       # it ended meanwhile, by its timeout
            pass

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        if self.done is not None:
            os.close(self.done)
            self.done = None
        shutil.rmtree(self.tmp, ignore_errors=True)
        shutil.rmtree(self.work, ignore_errors=True)


class _Body(io.BytesIO):
    """The Payload of an Invoke response: read() as botocore's StreamingBody."""
