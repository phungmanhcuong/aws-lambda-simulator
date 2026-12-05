"""The Lambda engine: functions, versions and aliases in memory; Invoke runs the Python handler in a child process.

Response shapes, error codes and messages follow recordings of real AWS Lambda (tests/fixtures/real).
"""
from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Optional

ACCOUNT = "123456789012"
BOOTSTRAP = str(Path(__file__).with_name("bootstrap.py"))
RUNTIMES = {"python3.9", "python3.10", "python3.11", "python3.12", "python3.13", "python3.14"}
RETIRED = {"python2.7", "python3.6", "python3.7", "python3.8"}
RESERVED_ENV = ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ACCESS_KEY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_KEY",
                "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "AWS_EXECUTION_ENV",
                "AWS_LAMBDA_FUNCTION_NAME", "AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "AWS_LAMBDA_FUNCTION_VERSION",
                "AWS_LAMBDA_LOG_GROUP_NAME", "AWS_LAMBDA_LOG_STREAM_NAME", "AWS_LAMBDA_RUNTIME_API", "LAMBDA_TASK_ROOT",
                "LAMBDA_RUNTIME_DIR", "_HANDLER", "_X_AMZN_TRACE_ID", "AWS_LAMBDA_INITIALIZATION_TYPE", "TZ")
SUCCESS = {"CreateFunction": 201, "PublishVersion": 201, "CreateAlias": 201, "DeleteFunction": 204, "DeleteAlias": 204,
           "TagResource": 204, "UntagResource": 204, "DeleteFunctionConcurrency": 204}
ALIAS_NAME = re.compile(r"(?!^[0-9]+$)([a-zA-Z0-9-_]+)")


class LambdaError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, kind: str = "User"):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.status, self.kind = code, message, status, kind


class NotSimulated(NotImplementedError):
    """The operation or option is outside what this simulator covers (see docs/limits.md)."""


def invalid(message: str) -> LambdaError:
    return LambdaError("InvalidParameterValueException", message)


def not_found(what: str) -> LambdaError:
    return LambdaError("ResourceNotFoundException", what, 404)


class Function:
    def __init__(self, name: str):
        self.name = name
        self.latest: dict = {}
        self.versions: dict = {}          # "1" -> config snapshot
        self.aliases: dict = {}
        self.next_version = 1
        self.tags: dict = {}
        self.concurrency: Optional[int] = None


class Engine:
    def __init__(self, python: Optional[str] = None):
        self.functions: dict = {}
        self.python = python or sys.executable
        self.region = "us-east-1"
        self.code: dict = {}               # CodeSha256 -> zip bytes
        self._dirs: dict = {}
        self.invocations: list = []        # (function, version, event, outcome) of asynchronous invocations too

    def close(self):
        for d in self._dirs.values():
            shutil.rmtree(d, ignore_errors=True)
        self._dirs = {}

    def call(self, operation: str, params: dict, request: dict) -> dict:
        method = getattr(self, "op_" + operation, None)
        if method is None:
            raise NotSimulated(f"lambda.{operation} is not simulated")
        self.region = request.get("region") or "us-east-1"
        self._settle()
        out = method(params)
        if operation in SUCCESS:
            out["_status"] = SUCCESS[operation]
        return out

    # -- names
    def _arn(self, name: str, qualifier: Optional[str] = None) -> str:
        return f"arn:aws:lambda:{self.region}:{ACCOUNT}:function:{name}" + (f":{qualifier}" if qualifier else "")

    @staticmethod
    def _split(ref: str) -> tuple:
        parts = ref.split(":")
        if parts[0] == "arn":
            return parts[6], (parts[7] if len(parts) > 7 else None)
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

    # -- state
    def _settle(self):
        """A create or an update is in progress until the next call; real Lambda needs about a second."""
        for fn in self.functions.values():
            for c in [fn.latest, *fn.versions.values()]:
                if c.pop("_pending", None):
                    c["RevisionId"] = str(uuid.uuid4())
                    for k in ("StateReason", "StateReasonCode", "LastUpdateStatusReason", "LastUpdateStatusReasonCode"):
                        c.pop(k, None)
                    c["State"], c["LastUpdateStatus"] = "Active", "Successful"

    def _view(self, fn: Function, c: dict, arn_qualifier: Optional[str], listing: bool = False) -> dict:
        out = {k: copy.deepcopy(v) for k, v in c.items() if not k.startswith("_")}
        out["FunctionArn"] = self._arn(fn.name, arn_qualifier)
        if listing:
            for k in ("State", "LastUpdateStatus", "StateReason", "StateReasonCode", "RuntimeVersionConfig",
                      "LastUpdateStatusReason", "LastUpdateStatusReasonCode"):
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
        except (zipfile.BadZipFile, ValueError, OSError):
            raise invalid("Could not unzip uploaded file. Please check your file, then try to upload again.") from None
        sha = base64.b64encode(hashlib.sha256(raw).digest()).decode()
        self.code[sha] = raw
        return sha, len(raw)

    @staticmethod
    def _check_config(p: dict):
        if "Handler" in p and not re.fullmatch(r"[^\s]+", p["Handler"]):
            raise LambdaError("ValidationException", f"1 validation error detected: Value '{p['Handler']}' at 'handler' "
                              "failed to satisfy constraint: Member must satisfy regular expression pattern: [^\\s]+")
        if p.get("MemorySize", 128) > 10240:
            raise LambdaError("ValidationException", "'MemorySize' value failed to satisfy constraint: Member must have "
                                                     "value less than or equal to 10240")
        runtime = p.get("Runtime")
        if runtime in RETIRED:
            raise invalid(f"The runtime parameter of {runtime} is no longer supported for creating or updating AWS "
                          "Lambda functions. We recommend you use a supported runtime while creating or updating "
                          "functions.")
        if runtime is not None and runtime not in RUNTIMES:
            raise NotSimulated(f"lambda runtime {runtime!r} is not simulated: only Python runtimes run here")
        bad = [k for k in (p.get("Environment") or {}).get("Variables") or {} if k in RESERVED_ENV]
        if bad:
            raise invalid("Lambda was unable to configure your environment variables because the environment variables "
                          "you have provided contains reserved keys that are currently not supported for modification. "
                          "Reserved keys used in this request: " + ", ".join(bad))

    # -- functions
    def op_CreateFunction(self, p):
        name, _ = self._split(p["FunctionName"])
        if p.get("PackageType", "Zip") != "Zip" or p.get("Layers") or p.get("VpcConfig"):
            raise NotSimulated("lambda.CreateFunction with container images, layers or a VPC is not simulated")
        self._check_config(p)
        role = p["Role"].split(":")
        if len(role) > 4 and role[4] != ACCOUNT:
            raise LambdaError("AccessDeniedException", "Cross-account pass role is not allowed.", 403)
        code = p.get("Code") or {}
        if "ZipFile" not in code:
            if code:
                raise NotSimulated("lambda.CreateFunction with code from S3 or an image is not simulated")
            raise invalid("Please provide a source for function code.")
        sha, size = self._store_code(code["ZipFile"])
        if name in self.functions:
            raise LambdaError("ResourceConflictException", f"Function already exist: {name}", 409)
        fn = Function(name)
        c = {"FunctionName": name, "FunctionArn": "", "Runtime": p.get("Runtime", "python3.12"), "Role": p["Role"],
             "Handler": p.get("Handler", ""), "CodeSize": size, "Description": p.get("Description", ""),
             "Timeout": p.get("Timeout", 3), "MemorySize": p.get("MemorySize", 128), "LastModified": self._now(),
             "CodeSha256": sha, "Version": "$LATEST"}
        if (p.get("Environment") or {}).get("Variables"):
            c["Environment"] = {"Variables": dict(p["Environment"]["Variables"])}
        c.update({"TracingConfig": {"Mode": (p.get("TracingConfig") or {}).get("Mode", "PassThrough")},
                  "RevisionId": str(uuid.uuid4()), "State": "Pending", "StateReason": "The function is being created.",
                  "StateReasonCode": "Creating", "PackageType": "Zip",
                  "Architectures": list(p.get("Architectures") or ["x86_64"]),
                  "EphemeralStorage": {"Size": (p.get("EphemeralStorage") or {}).get("Size", 512)},
                  "SnapStart": {"ApplyOn": "None", "OptimizationStatus": "Off"},
                  "RuntimeVersionConfig": {"RuntimeVersionArn": f"arn:aws:lambda:{self.region}::runtime:simulated"},
                  "LoggingConfig": {"LogFormat": "Text", "LogGroup": f"/aws/lambda/{name}"}, "_pending": True})
        fn.latest = c
        fn.tags = dict(p.get("Tags") or {})
        self.functions[name] = fn
        if p.get("Publish"):
            v = self._publish(fn, pending=True)
            return self._view(fn, v, None)
        return self._view(fn, c, None)

    def _publish(self, fn: Function, pending: bool = False, description: Optional[str] = None) -> dict:
        v = copy.deepcopy(fn.latest)
        v["Version"] = str(fn.next_version)
        fn.next_version += 1
        v["RevisionId"] = str(uuid.uuid4())
        if description is not None:
            v["Description"] = description
        for k in ("StateReason", "StateReasonCode", "LastUpdateStatusReason", "LastUpdateStatusReasonCode", "_pending"):
            v.pop(k, None)
        if pending:
            v.update(State="Pending", StateReason="The function is being created.", StateReasonCode="Creating",
                     _pending=True)
            v.pop("LastUpdateStatus", None)
        else:
            v.update(State="Active", LastUpdateStatus="Successful")
        v["_basis"] = self._basis(fn.latest)
        fn.versions[v["Version"]] = v
        return v

    @staticmethod
    def _basis(c: dict) -> str:
        skip = ("RevisionId", "LastModified", "State", "LastUpdateStatus", "StateReason", "StateReasonCode",
                "LastUpdateStatusReason", "LastUpdateStatusReasonCode", "Version")
        return json.dumps({k: v for k, v in c.items() if k not in skip and not k.startswith("_")}, sort_keys=True)

    def op_GetFunction(self, p):
        fn, q = self._find(p)
        c, _, used = self._config(fn, q)
        out = {"Configuration": self._view(fn, c, used), "Code": {"RepositoryType": "S3",
                                                                   "Location": "https://simulated.invalid/code"}}
        if fn.tags:
            out["Tags"] = dict(fn.tags)
        if fn.concurrency is not None:
            out["Concurrency"] = {"ReservedConcurrentExecutions": fn.concurrency}
        return out

    def op_GetFunctionConfiguration(self, p):
        fn, q = self._find(p)
        c, _, used = self._config(fn, q)
        return self._view(fn, c, used)

    def _updatable(self, p: dict) -> Function:
        fn, q = self._find(p)
        if q not in (None, "$LATEST"):
            raise invalid("This API only supports unqualified ARN or $LATEST.")
        if p.get("RevisionId") and p["RevisionId"] != fn.latest["RevisionId"]:
            raise LambdaError("PreconditionFailedException", "The Revision Id provided does not match the latest "
                              "Revision Id. Call the GetFunction/GetAlias API to retrieve the latest Revision Id", 412)
        return fn

    @staticmethod
    def _touch(c: dict):
        c.update(RevisionId=str(uuid.uuid4()), State="Active", LastUpdateStatus="InProgress",
                 LastUpdateStatusReason="The function is being created.", LastUpdateStatusReasonCode="Creating",
                 _pending=True)

    def op_UpdateFunctionConfiguration(self, p):
        fn = self._updatable(p)
        self._check_config(p)
        c = fn.latest
        for k in ("Runtime", "Role", "Handler", "Description", "Timeout", "MemorySize"):
            if k in p:
                c[k] = p[k]
        if "Environment" in p:
            variables = (p["Environment"] or {}).get("Variables")
            if variables:
                c["Environment"] = {"Variables": dict(variables)}
            else:
                c.pop("Environment", None)
        c["LastModified"] = self._now()
        self._touch(c)
        return self._view(fn, self._ordered(c), None)

    @staticmethod
    def _ordered(c: dict) -> dict:
        return c

    def op_UpdateFunctionCode(self, p):
        fn = self._updatable(p)
        if "ZipFile" not in p:
            raise NotSimulated("lambda.UpdateFunctionCode with code from S3 or an image is not simulated")
        sha, size = self._store_code(p["ZipFile"])
        if p.get("DryRun"):
            return self._view(fn, fn.latest, None)
        c = fn.latest
        c.update(CodeSha256=sha, CodeSize=size, LastModified=self._now())
        self._touch(c)
        if p.get("Publish"):
            v = self._publish(fn, pending=True)
            return self._view(fn, v, v["Version"])
        return self._view(fn, c, None)

    def op_DeleteFunction(self, p):
        fn, q = self._find(p)
        if q == "$LATEST":
            raise invalid("$LATEST version cannot be deleted without deleting the function.")
        if q is None:
            del self.functions[fn.name]
            return {"StatusCode": 204}
        if q in fn.versions:
            used = sorted(a for a, v in fn.aliases.items() if v["FunctionVersion"] == q
                          or q in ((v.get("RoutingConfig") or {}).get("AdditionalVersionWeights") or {}))
            if used:
                raise LambdaError("ResourceConflictException", "Unable to delete version because the following aliases "
                                  f"reference it: [{', '.join(used)}]", 409)
            del fn.versions[q]
        return {"StatusCode": 204}

    def op_ListFunctions(self, p):
        return {"Functions": [self._view(fn, fn.latest, None, listing=True) for _, fn in sorted(self.functions.items())]}

    # -- versions and aliases
    def op_PublishVersion(self, p):
        fn, _ = self._find(p)
        latest = fn.latest
        if p.get("CodeSha256") and p["CodeSha256"] != latest["CodeSha256"]:
            raise invalid(f"CodeSHA256 ({p['CodeSha256']}) is different from current CodeSHA256 in $LATEST "
                          f"({latest['CodeSha256']}). Please try again with the CodeSHA256 in $LATEST.")
        if p.get("RevisionId") and p["RevisionId"] != latest["RevisionId"]:
            raise LambdaError("PreconditionFailedException", "The Revision Id provided does not match the latest "
                              "Revision Id. Call the GetFunction/GetAlias API to retrieve the latest Revision Id", 412)
        if fn.versions:
            last = fn.versions[max(fn.versions, key=int)]
            if last.get("_basis") == self._basis(latest):      # nothing changed: the last version again
                return self._view(fn, last, last["Version"])
        v = self._publish(fn, description=p.get("Description"))
        return self._view(fn, v, v["Version"])

    def op_ListVersionsByFunction(self, p):
        fn, _ = self._find(p)
        rows = [self._view(fn, fn.latest, "$LATEST", listing=True)]
        rows += [self._view(fn, fn.versions[k], k, listing=True) for k in sorted(fn.versions, key=int)]
        return {"Versions": rows}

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

    def op_CreateAlias(self, p):
        fn, _ = self._find(p)
        name = p["Name"]
        if not ALIAS_NAME.fullmatch(name):
            raise LambdaError("ValidationException", f"1 validation error detected: Value '{name}' at 'name' failed to "
                              "satisfy constraint: Member must satisfy regular expression pattern: "
                              "(?!^[0-9]+$)([a-zA-Z0-9-_]+)")
        if name in fn.aliases:
            raise LambdaError("ResourceConflictException", "Alias already exists: " + self._arn(fn.name, name), 409)
        self._check_version(fn, p["FunctionVersion"])
        fn.aliases[name] = {"Name": name, "FunctionVersion": p["FunctionVersion"], "Description": p.get("Description", ""),
                            "RoutingConfig": copy.deepcopy(p.get("RoutingConfig")), "RevisionId": str(uuid.uuid4())}
        return self._alias_view(fn, fn.aliases[name])

    def op_GetAlias(self, p):
        fn, _ = self._find(p)
        if p["Name"] not in fn.aliases:
            raise not_found("Cannot find alias arn: " + self._arn(fn.name, p["Name"]))
        return self._alias_view(fn, fn.aliases[p["Name"]])

    def op_UpdateAlias(self, p):
        fn, _ = self._find(p)
        a = fn.aliases.get(p["Name"])
        if a is None:
            raise not_found("Alias not found: " + self._arn(fn.name, p["Name"]))
        if p.get("RevisionId") and p["RevisionId"] != a["RevisionId"]:
            raise LambdaError("PreconditionFailedException", "The Revision Id provided does not match the latest "
                              "Revision Id. Call the GetFunction/GetAlias API to retrieve the latest Revision Id", 412)
        if "FunctionVersion" in p:
            self._check_version(fn, p["FunctionVersion"])
            a["FunctionVersion"] = p["FunctionVersion"]
        if "Description" in p:
            a["Description"] = p["Description"]
        if "RoutingConfig" in p:
            a["RoutingConfig"] = copy.deepcopy(p["RoutingConfig"])
        a["RevisionId"] = str(uuid.uuid4())
        return self._alias_view(fn, a)

    def op_DeleteAlias(self, p):
        fn, _ = self._find(p)
        fn.aliases.pop(p["Name"], None)
        return {}

    def op_ListAliases(self, p):
        fn, _ = self._find(p)
        want = p.get("FunctionVersion")
        return {"Aliases": [self._alias_view(fn, a) for _, a in sorted(fn.aliases.items())
                            if want is None or a["FunctionVersion"] == want]}

    # -- concurrency and tags
    def op_PutFunctionConcurrency(self, p):
        fn, _ = self._find(p)
        fn.concurrency = p["ReservedConcurrentExecutions"]
        return {"ReservedConcurrentExecutions": fn.concurrency}

    def op_GetFunctionConcurrency(self, p):
        fn, _ = self._find(p)
        return {} if fn.concurrency is None else {"ReservedConcurrentExecutions": fn.concurrency}

    def op_DeleteFunctionConcurrency(self, p):
        fn, _ = self._find(p)
        fn.concurrency = None
        return {}

    def op_ListTags(self, p):
        fn, _ = self._find(p, "Resource")
        return {"Tags": dict(fn.tags)}

    def op_TagResource(self, p):
        fn, _ = self._find(p, "Resource")
        fn.tags.update(p["Tags"])
        return {}

    def op_UntagResource(self, p):
        fn, _ = self._find(p, "Resource")
        for k in p["TagKeys"]:
            fn.tags.pop(k, None)
        return {}

    # -- invoke
    def _code_dir(self, sha: str) -> str:
        if sha not in self._dirs:
            d = tempfile.mkdtemp(prefix="lambda-simulator-")
            with zipfile.ZipFile(io.BytesIO(self.code[sha])) as z:
                z.extractall(d)
            self._dirs[sha] = d
        return self._dirs[sha]

    def op_Invoke(self, p):
        fn, q = self._find(p, implied="$LATEST")
        c, version, _ = self._config(fn, q)
        raw = p.get("Payload")
        if hasattr(raw, "read"):
            raw = raw.read()
        raw = raw.encode() if isinstance(raw, str) else bytes(raw or b"")
        if raw:
            def refuse(word):
                raise ValueError(f"Non-standard token '{word}'")

            try:
                json.loads(raw, parse_constant=refuse)
            except ValueError as e:
                raise LambdaError("InvalidRequestContentException", "Could not parse request body into json: Could not "
                                  f"parse payload into json: {e}") from None
        kind = p.get("InvocationType", "RequestResponse")
        if kind == "DryRun":
            return {"StatusCode": 204, "Payload": _Body(b""), "_status": 204}
        if fn.concurrency == 0:
            raise LambdaError("TooManyRequestsException", "Rate Exceeded.", 429)
        result = self._run(fn, c, version, raw, self._arn(fn.name, q))
        self.invocations.append({"FunctionName": fn.name, "Version": version, "InvocationType": kind, **result})
        if kind == "Event":
            return {"StatusCode": 202, "Payload": _Body(b""), "_status": 202}
        out = {"StatusCode": 200}
        if result["error"]:
            out["FunctionError"] = "Unhandled"
        if p.get("LogType") == "Tail":
            out["LogResult"] = base64.b64encode(result["log"].encode()[-4096:]).decode()
        out["ExecutedVersion"] = version
        out["Payload"] = _Body(result["payload"])
        return out

    def _run(self, fn: Function, c: dict, version: str, raw: bytes, invoked_arn: str) -> dict:
        request_id = str(uuid.uuid4())
        env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
        env.update({k: str(v) for k, v in ((c.get("Environment") or {}).get("Variables") or {}).items()})
        env.update({"AWS_REGION": self.region, "AWS_DEFAULT_REGION": self.region, "AWS_LAMBDA_FUNCTION_NAME": fn.name,
                    "AWS_LAMBDA_FUNCTION_VERSION": version, "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": str(c["MemorySize"]),
                    "AWS_LAMBDA_LOG_GROUP_NAME": f"/aws/lambda/{fn.name}",
                    "AWS_LAMBDA_LOG_STREAM_NAME": datetime.date.today().strftime("%Y/%m/%d") + f"/[{version}]simulated",
                    "AWS_EXECUTION_ENV": "AWS_Lambda_" + c["Runtime"], "_HANDLER": c["Handler"],
                    "LAMBDA_TASK_ROOT": self._code_dir(c["CodeSha256"]), "_SIM_REQUEST_ID": request_id, "_SIM_INVOKED_ARN": invoked_arn,
                    "_SIM_TIMEOUT": str(c["Timeout"]), "PYTHONDONTWRITEBYTECODE": "1"})
        fd, result_path = tempfile.mkstemp(prefix="lambda-simulator-result-")
        os.close(fd)
        log = f"START RequestId: {request_id} Version: {version}\n"
        try:
            try:
                done = subprocess.run([self.python, BOOTSTRAP, self._code_dir(c["CodeSha256"]), c["Handler"], result_path],
                                      input=raw, capture_output=True, env=env, timeout=c["Timeout"] + 10)
            except subprocess.TimeoutExpired as e:
                log += (e.stdout or b"").decode(errors="replace")
                payload = json.dumps({"errorType": "Sandbox.Timedout", "errorMessage": f"RequestId: {request_id} Error: "
                                      f"Task timed out after {c['Timeout']:.2f} seconds"}, separators=(",", ":"))
                return {"error": True, "payload": payload.encode(), "log": log + self._report(request_id, c), "request_id": request_id}
            log += done.stdout.decode(errors="replace") + done.stderr.decode(errors="replace")
            text = Path(result_path).read_text(encoding="utf-8")
        finally:
            os.unlink(result_path)
        if not text:        # the process ended without an answer (sys.exit, a signal, a crash of the interpreter)
            code = done.returncode
            why = "Runtime exited without providing a reason" if code == 0 else "Runtime exited with error: " + (
                {2: "signal: interrupt", 9: "signal: killed", 15: "signal: terminated",
                 11: "signal: segmentation fault"}.get(-code, f"signal: {-code}") if code < 0 else f"exit status {code}")
            payload = json.dumps({"errorType": "Runtime.ExitError", "errorMessage": f"RequestId: {request_id} Error: "
                                  f"{why}"}, separators=(",", ":"))
            return {"error": True, "payload": payload.encode(), "log": log + self._report(request_id, c), "request_id": request_id}
        outcome = json.loads(text)
        value = outcome["value"]
        if outcome["kind"] == "timeout":
            payload = json.dumps({"errorType": "Sandbox.Timedout", "errorMessage": f"RequestId: {request_id} Error: "
                                  f"Task timed out after {c['Timeout']:.2f} seconds"}, separators=(",", ":"))
            return {"error": True, "payload": payload.encode(), "log": log + self._report(request_id, c), "request_id": request_id}
        if outcome["kind"] == "ok":
            payload, error = value.encode(), False
        elif outcome["kind"] == "bytes":        # real Lambda sends returned bytes as they are
            payload, error = base64.b64decode(value), False
        else:
            if outcome["kind"] == "request":
                value = {"errorMessage": value, "errorType": "Runtime.UnmarshalError", "requestId": request_id,
                         "stackTrace": []}
            payload = json.dumps(value, ensure_ascii=False).encode()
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


class _Body(io.BytesIO):
    """The Payload of an Invoke response: read() as botocore's StreamingBody."""
