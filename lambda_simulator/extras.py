"""More of Lambda for the engine: event invoke configuration and asynchronous invocations, function URL
configuration, permissions and the resource policy, layers."""
from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import io
import json
import re
import uuid
import zipfile
from typing import Optional

MISSING = "The resource you requested does not exist."
METHODS = ("GET", "PUT", "POST", "DELETE", "HEAD", "PATCH", "*")
LAYER_RUNTIMES = ("nodejs20.x", "python3.14", "provided.al2023", "python3.15", "python3.12", "python3.13", "nodejs24.x",
                  "nodejs22.x", "nodejs26.x", "java25", "python3.10", "python3.11", "java21", "ruby3.3", "ruby3.4",
                  "ruby4.0", "ruby3.2", "python3.8", "python3.9", "java17.al2023", "java17", "nodejs16.x", "dotnet10",
                  "dotnet8", "java8.al2023", "java11", "dotnet6", "nodejs18.x", "provided.al2", "java8.al2",
                  "java11.al2023")      # in the order real Lambda lists them (recorded 2026-12-05)
LAYER_ARN = re.compile(r"arn:(aws[a-zA-Z-]*)?:lambda:[a-z0-9-]+:\d{12}:layer:([a-zA-Z0-9-_]+):([0-9]+)")
LAYER_RULE = ("Member must satisfy constraint: [Member must have length less than or equal to 2048, Member must have "
              "length greater than or equal to 1, Member must satisfy regular expression pattern: ((arn:(aws[a-zA-Z-]*)?"
              ":lambda:(eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\\d{1}:\\d{12}:layer:[a-zA-Z0-9-_]+:[0-9]+)|"
              "(arn:[a-zA-Z0-9-]+:lambda:::awslayer:[a-zA-Z0-9-_]+)), Member must not be null]")
DESTINATION = re.compile(r"arn:(aws[a-zA-Z0-9-]*):([a-zA-Z0-9\-])+:([a-z0-9-]*):(\d{12})?:(.*)")


class Extras:
    # ------------------------------------------------------------------------------- event invoke configuration
    def _invoke_target(self, p: dict, creating: bool = False) -> tuple:
        """(function, qualifier) an event invoke configuration belongs to; the qualifier is "$LATEST" when none is given."""
        from .engine import not_found
        name, q = self._split(p["FunctionName"])
        q = p.get("Qualifier") or q or "$LATEST"
        fn = self.functions.get(name)
        if fn is None or (q != "$LATEST" and q not in fn.versions and q not in fn.aliases):
            if creating or fn is not None:
                raise not_found("The function doesn't exist.")
            raise not_found(f"The function {self._arn(name, q)} doesn't have an EventInvokeConfig")
        return fn, q

    def _invoke_config(self, fn, q: str) -> dict:
        from .engine import not_found
        if q not in fn.invoke_configs:
            raise not_found(f"The function {self._arn(fn.name, q)} doesn't have an EventInvokeConfig")
        return fn.invoke_configs[q]

    def _invoke_view(self, fn, q: str) -> dict:
        c = fn.invoke_configs[q]
        out = {"LastModified": c["LastModified"], "FunctionArn": self._arn(fn.name, q)}
        for key in ("MaximumRetryAttempts", "MaximumEventAgeInSeconds"):
            if c.get(key) is not None:
                out[key] = c[key]
        out["DestinationConfig"] = {"OnSuccess": copy.deepcopy(c["DestinationConfig"].get("OnSuccess") or {}),
                                    "OnFailure": copy.deepcopy(c["DestinationConfig"].get("OnFailure") or {})}
        return out

    def _check_invoke_config(self, fn, p: dict):
        from .engine import constraint, invalid
        if p.get("MaximumRetryAttempts") is not None and p["MaximumRetryAttempts"] > 2:
            raise constraint(p["MaximumRetryAttempts"], "maximumRetryAttempts", "Member must have value less than or equal to 2")
        if p.get("MaximumEventAgeInSeconds") is not None and p["MaximumEventAgeInSeconds"] > 21600:
            raise constraint(p["MaximumEventAgeInSeconds"], "maximumEventAgeInSeconds",
                             "Member must have value less than or equal to 21600")
        for side in ("OnFailure", "OnSuccess"):
            arn = ((p.get("DestinationConfig") or {}).get(side) or {}).get("Destination")
            if arn is None:
                continue
            if not DESTINATION.fullmatch(arn):
                raise constraint(arn, f"destinationConfig.on{side[2:]}.destination", "Member must satisfy regular expression "
                                 "pattern: $|kafka://([^.]([a-zA-Z0-9\\-_.]{0,248}))|arn:(aws[a-zA-Z0-9-]*):([a-zA-Z0-9\\-])+:"
                                 "((eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\\d{1})?:(\\d{12})?:(.*)")
            if arn.split(":")[2] == "lambda" and arn.split(":")[6:7] == [fn.name]:
                raise invalid("You can't specify the function as a destination for itself.")
            if arn.split(":")[2] == "lambda" and arn not in self.destinations and not getattr(self, "role_can_invoke", False):
                # Lambda checks that the execution role may invoke the destination; a role with only the basic execution
                # policy may not (every recording). Simulator(role_can_invoke=True) for a role that may.
                raise invalid(f"The function execution role does not have permissions to call InvokeFunction on {arn}")
            if arn not in self.destinations and not (arn.split(":")[2] == "lambda" and arn.split(":")[6:7] and
                                                     arn.split(":")[6] in self.functions):
                raise invalid(f"The destination ARN {arn} is invalid.")

    def op_PutFunctionEventInvokeConfig(self, p):
        from .engine import invalid
        fn, q = self._invoke_target(p, creating=True)
        self._check_invoke_config(fn, p)
        if p.get("MaximumRetryAttempts") is None and p.get("MaximumEventAgeInSeconds") is None and not p.get("DestinationConfig"):
            raise invalid("You must specify at least one of error handling or destination setting.")
        fn.invoke_configs[q] = {"LastModified": self._moment(), "MaximumRetryAttempts": p.get("MaximumRetryAttempts"),
                                "MaximumEventAgeInSeconds": p.get("MaximumEventAgeInSeconds"),
                                "DestinationConfig": copy.deepcopy(p.get("DestinationConfig") or {}),
                                "_seq": self._next_seq()}
        return self._invoke_view(fn, q)

    def op_UpdateFunctionEventInvokeConfig(self, p):
        fn, q = self._invoke_target(p)
        c = self._invoke_config(fn, q)
        self._check_invoke_config(fn, p)
        for key in ("MaximumRetryAttempts", "MaximumEventAgeInSeconds"):
            if p.get(key) is not None:
                c[key] = p[key]
        if p.get("DestinationConfig") is not None:
            c["DestinationConfig"] = copy.deepcopy(p["DestinationConfig"])
        c["LastModified"], c["_seq"] = self._moment(), self._next_seq()
        return self._invoke_view(fn, q)

    def op_GetFunctionEventInvokeConfig(self, p):
        fn, q = self._invoke_target(p)
        self._invoke_config(fn, q)
        return self._invoke_view(fn, q)

    def op_DeleteFunctionEventInvokeConfig(self, p):
        fn, q = self._invoke_target(p)
        self._invoke_config(fn, q)
        del fn.invoke_configs[q]
        return {"_status": 204}

    def op_ListFunctionEventInvokeConfigs(self, p):
        fn, _ = self._find(p)
        # aliases first, then the others oldest change first (three recordings)
        order = sorted(fn.invoke_configs, key=lambda q: (0 if q not in (None, "$LATEST") and not str(q).isdigit() else 1,
                                                         fn.invoke_configs[q].get("_seq", 0)))
        return self._paged([self._invoke_view(fn, q) for q in order], p, "FunctionEventInvokeConfigs")

    def _next_seq(self) -> int:
        self.__dict__["_config_seq"] = self.__dict__.get("_config_seq", 0) + 1
        return self.__dict__["_config_seq"]

    @staticmethod
    def _moment() -> datetime.datetime:
        return datetime.datetime.now(datetime.timezone.utc)

    # -- asynchronous invocations
    def _run_async(self, fn, c: dict, version: str, q: Optional[str], raw: bytes):
        """An Event invocation: the function runs, an error is retried (twice unless configured), then the result goes
        to the destination that is configured. Real Lambda waits a minute and then two between the attempts; here they
        follow at once."""
        config = fn.invoke_configs.get(q or "$LATEST") or {}
        retries = config.get("MaximumRetryAttempts")
        retries = 2 if retries is None else retries
        arn = self._arn(fn.name, q)
        result, attempts = None, 0
        for attempts in range(1, retries + 2):
            result = self._run(fn, c, version, raw, arn)
            self.invocations.append({"FunctionName": fn.name, "Version": version, "InvocationType": "Event",
                                     "Attempt": attempts, **result})
            if not result["error"]:
                break
        side = "OnFailure" if result["error"] else "OnSuccess"
        destination = ((config.get("DestinationConfig") or {}).get(side) or {}).get("Destination")
        if destination is None:
            return

        def loaded(data: bytes):
            try:
                return json.loads(data)
            except ValueError:
                return data.decode(errors="replace")
        record = {"version": "1.0", "timestamp": self._moment().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                  "requestContext": {"requestId": result["request_id"], "functionArn": self._arn(fn.name, q or "$LATEST"),
                                     "condition": "RetriesExhausted" if result["error"] else "Success",
                                     "approximateInvokeCount": attempts},
                  "requestPayload": loaded(raw or b"{}"),
                  "responseContext": {"statusCode": 200, "executedVersion": version,
                                      **({"functionError": "Unhandled"} if result["error"] else {})},
                  "responsePayload": loaded(result["payload"])}
        self.delivered.append({"Destination": destination, "Kind": side, "Record": record})
        target = self.destinations.get(destination)
        if callable(target):
            target(record)
        elif destination.split(":")[2] == "lambda" and destination.split(":")[6] in self.functions:
            other = self.functions[destination.split(":")[6]]
            self._run_async(other, other.latest, "$LATEST", None, json.dumps(record).encode())

    # ------------------------------------------------------------------------------- function URLs
    def _url_target(self, p: dict, creating: bool = False) -> tuple:
        from .engine import constraint, not_found
        name, q = self._split(p["FunctionName"])
        q = p.get("Qualifier") or q
        if q is not None and not re.fullmatch(r"(?!^\d+$)^[0-9a-zA-Z-_]+$", q):
            raise constraint(q, "qualifier", "Member must satisfy regular expression pattern: ((?!^\\d+$)^[0-9a-zA-Z-_]+$)")
        fn = self.functions.get(name)
        # a URL config of an alias still answers after the alias is deleted (one recording)
        if fn is None or (q is not None and q not in fn.aliases and (creating or q not in fn.urls)):
            raise not_found("Function does not exist" if creating and fn is not None else MISSING)
        return fn, q

    def _check_cors(self, cors: Optional[dict]):
        from .engine import constraint, invalid
        if not cors:
            return
        if cors.get("MaxAge") is not None and cors["MaxAge"] > 86400:
            raise constraint(cors["MaxAge"], "cors.maxAge", "Member must have value less than or equal to 86400")
        methods = list(cors.get("AllowMethods") or [])
        shown = "[" + ", ".join(methods) + "]"
        if len(methods) > 6:
            raise constraint(shown, "cors.allowMethods", "Member must have length less than or equal to 6")
        if any(len(m) > 6 for m in methods):
            raise constraint(shown, "cors.allowMethods", "Member must satisfy constraint: [Member must have length less "
                             "than or equal to 6, Member must have length greater than or equal to 0, Member must satisfy "
                             "regular expression pattern: .*, Member must not be null]")
        for m in methods:
            if m not in METHODS:
                raise invalid(f"{m} isn't a valid method. You can use GET, PUT, POST, DELETE, HEAD, PATCH, and the wildcard "
                              "character (*).")
        if "*" in methods and len(methods) > 1:
            raise invalid("You can't specify additional fields for AllowMethods because you already specified the wildcard "
                          "character (*).")
        origins = cors.get("AllowOrigins") or []
        if not origins:
            raise invalid("You can't leave AllowOrigins as empty when Cors is enabled.")
        for o in origins:
            if not re.fullmatch(r"\*|https?://[^\s/]+", o):
                raise invalid(f"{o} isn't a valid origin. An origin must be in a valid URL format. For example: "
                              "https://www.example.com, https://*, or the wildcard character (*).")

    def _url_view(self, fn, q, listing: bool = False, created: bool = False) -> dict:
        u = fn.urls[q]
        out = {"FunctionUrl": u["FunctionUrl"], "FunctionArn": self._arn(fn.name, q)}
        if listing:
            out.update(CreationTime=u["CreationTime"], LastModifiedTime=u["LastModifiedTime"])
            if u.get("Cors"):
                out["Cors"] = copy.deepcopy(u["Cors"])
            out.update(AuthType=u["AuthType"], InvokeMode=u["InvokeMode"])
            return out
        out["AuthType"] = u["AuthType"]
        if u.get("Cors"):
            out["Cors"] = copy.deepcopy(u["Cors"])
        out["CreationTime"] = u["CreationTime"]
        if not created:
            out.update(LastModifiedTime=u["LastModifiedTime"], InvokeMode=u["InvokeMode"])
        elif u["InvokeMode"] != "BUFFERED" or u.get("_mode_set"):    # named when it was given (recordings)
            out["InvokeMode"] = u["InvokeMode"]
        return out

    @staticmethod
    def _stamp() -> str:
        now = datetime.datetime.now(datetime.timezone.utc)
        return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond:06d}000Z"

    @staticmethod
    def _url_enums(p: dict):
        from .engine import constraint
        if p.get("AuthType") is not None and p["AuthType"] not in ("AWS_IAM", "NONE"):
            raise constraint(p["AuthType"], "authType", "Member must satisfy enum value set: [AWS_IAM, NONE]")
        if p.get("InvokeMode") is not None and p["InvokeMode"] not in ("RESPONSE_STREAM", "BUFFERED"):
            raise constraint(p["InvokeMode"], "invokeMode", "Member must satisfy enum value set: [RESPONSE_STREAM, "
                                                            "BUFFERED]")

    def op_CreateFunctionUrlConfig(self, p):
        from .engine import LambdaError
        self._url_enums(p)
        fn, q = self._url_target(p, creating=True)
        self._check_cors(p.get("Cors"))
        if q in fn.urls:
            raise LambdaError("ResourceConflictException", "Failed to create function url config for [functionArn = "
                              f"{self._arn(fn.name, q)}]. Error message:  FunctionUrlConfig exists for this Lambda function", 409)
        host = base64.b32encode(uuid.uuid4().bytes + uuid.uuid4().bytes[:4]).decode().lower().rstrip("=")
        now = self._stamp()
        fn.urls[q] = {"FunctionUrl": f"https://{host}.lambda-url.{self.region}.on.aws/", "AuthType": p["AuthType"],
                      "Cors": copy.deepcopy(p.get("Cors")), "CreationTime": now, "LastModifiedTime": now,
                      "InvokeMode": p.get("InvokeMode", "BUFFERED"), "_mode_set": "InvokeMode" in p}
        return {**self._url_view(fn, q, created=True), "_status": 201}

    def _url(self, p: dict) -> tuple:
        from .engine import not_found
        fn, q = self._url_target(p)
        if q not in fn.urls:
            raise not_found(MISSING)
        return fn, q

    def op_GetFunctionUrlConfig(self, p):
        fn, q = self._url(p)
        return self._url_view(fn, q)

    def op_UpdateFunctionUrlConfig(self, p):
        self._url_enums(p)
        fn, q = self._url(p)
        self._check_cors(p.get("Cors"))
        u = fn.urls[q]
        for key in ("AuthType", "InvokeMode"):
            if p.get(key) is not None:
                u[key] = p[key]
        if p.get("Cors") is not None:
            u["Cors"] = copy.deepcopy(p["Cors"])
        u["_mode_set"] = u.get("_mode_set") or p.get("InvokeMode") is not None
        u["LastModifiedTime"] = self._stamp()
        out = self._url_view(fn, q)
        if not u["_mode_set"]:        # the answer to an update names the invoke mode once one was ever given (recordings)
            out.pop("InvokeMode", None)
        return out

    def op_DeleteFunctionUrlConfig(self, p):
        fn, q = self._url(p)
        del fn.urls[q]
        return {"_status": 204}

    def op_ListFunctionUrlConfigs(self, p):
        fn, _ = self._find(p)
        order = sorted(fn.urls, key=lambda q: (q is None, q or ""))
        return self._paged([self._url_view(fn, q, listing=True) for q in order], p, "FunctionUrlConfigs")

    # ------------------------------------------------------------------------------- permissions
    def _policy_target(self, p: dict, lookup: bool = False) -> tuple:
        from .engine import not_found
        name, q = self._split(p["FunctionName"])
        q = p.get("Qualifier") or q
        fn = self.functions.get(name)
        if fn is None:
            raise not_found(MISSING if lookup else "Function not found: " + self._arn(name, q))
        if q is not None and q not in fn.versions and q not in fn.aliases and q != "$LATEST":
            raise not_found(MISSING if lookup else "Function not found: " + self._arn(name, q))
        return fn, q

    def op_AddPermission(self, p):
        from .engine import LambdaError, constraint, invalid
        sid = p["StatementId"]
        if not re.fullmatch(r"[a-zA-Z0-9-_]+", sid):
            raise constraint(sid, "statementId", "Member must satisfy regular expression pattern: ([a-zA-Z0-9-_]+)")
        fn, q = self._policy_target(p)
        policy = fn.policies.setdefault(q, {"Statement": [], "RevisionId": str(uuid.uuid4())})
        try:
            if p.get("RevisionId") and p["RevisionId"] != policy["RevisionId"]:
                raise LambdaError("PreconditionFailedException", "The Revision Id provided does not match the latest "
                                  "Revision Id. Call the GetPolicy API to retrieve the latest Revision Id", 412)
            if any(s["Sid"] == sid for s in policy["Statement"]):
                raise LambdaError("ResourceConflictException", f"The statement id ({sid}) provided already exists. Please "
                                  "provide a new statement id, or remove the existing statement.", 409)
            principal = p["Principal"]
            if principal == "*":
                shown = "*"
            elif re.fullmatch(r"[a-z0-9.-]+\.amazonaws\.com(\.cn)?", principal):
                shown = {"Service": principal}
            elif re.fullmatch(r"\d{12}", principal) and principal != "000000000000":
                shown = {"AWS": f"arn:aws:iam::{principal}:root"}
            elif principal.startswith("arn:aws:iam::"):
                shown = {"AWS": principal}
            else:
                raise invalid("The provided principal was invalid. Please check the principal and try again.")
        except LambdaError:
            if not policy["Statement"]:
                fn.policies.pop(q, None)
            raise
        statement = {"Sid": sid, "Effect": "Allow", "Principal": shown, "Action": p["Action"], "Resource": self._arn(fn.name, q)}
        equals = {}
        if p.get("SourceAccount"):
            equals["AWS:SourceAccount"] = p["SourceAccount"]
        if p.get("FunctionUrlAuthType"):
            equals["lambda:FunctionUrlAuthType"] = p["FunctionUrlAuthType"]
        if p.get("PrincipalOrgID"):
            equals["aws:PrincipalOrgID"] = p["PrincipalOrgID"]
        condition = {}
        if equals:
            condition["StringEquals"] = equals
        if p.get("SourceArn"):
            condition["ArnLike"] = {"AWS:SourceArn": p["SourceArn"]}
        if condition:
            statement["Condition"] = condition
        policy["Statement"].append(statement)
        policy["RevisionId"] = str(uuid.uuid4())
        return {"Statement": json.dumps(statement, separators=(",", ":")), "_status": 201}

    def op_RemovePermission(self, p):
        from .engine import not_found
        fn, q = self._policy_target(p)
        policy = fn.policies.get(q) or {"Statement": []}
        left = [s for s in policy["Statement"] if s["Sid"] != p["StatementId"]]
        if len(left) == len(policy["Statement"]):
            raise not_found(f"Statement {p['StatementId']} is not found in resource policy.")
        if left:
            policy["Statement"], policy["RevisionId"] = left, str(uuid.uuid4())
        else:
            del fn.policies[q]
        return {"_status": 204}

    def op_GetPolicy(self, p):
        from .engine import not_found
        fn, q = self._policy_target(p, lookup=True)
        policy = fn.policies.get(q)
        if not policy or not policy["Statement"]:
            raise not_found(MISSING)
        document = {"Version": "2012-10-17", "Id": "default", "Statement": policy["Statement"]}
        return {"Policy": json.dumps(document, separators=(",", ":")), "RevisionId": policy["RevisionId"]}

    # ------------------------------------------------------------------------------- layers
    def _layer_arn(self, name: str, version: Optional[int] = None) -> str:
        from .engine import ACCOUNT
        return f"arn:aws:lambda:{self.region}:{ACCOUNT}:layer:{name}" + (f":{version}" if version is not None else "")

    @staticmethod
    def _layer_name(ref: str) -> str:
        return ref.split(":")[6] if ref.startswith("arn:") else ref

    def _layer_view(self, name: str, v: dict, listing: bool = False) -> dict:
        if listing:
            out = {"LayerVersionArn": self._layer_arn(name, v["Version"]), "Version": v["Version"]}
            if v["Description"]:
                out["Description"] = v["Description"]
            out["CreatedDate"] = v["CreatedDate"]
        else:
            out = {"Content": {"Location": "https://simulated.invalid/layer", "CodeSha256": v["CodeSha256"],
                               "CodeSize": v["CodeSize"]},
                   "LayerArn": self._layer_arn(name), "LayerVersionArn": self._layer_arn(name, v["Version"]),
                   "Description": v["Description"], "CreatedDate": v["CreatedDate"], "Version": v["Version"]}
        for key in ("CompatibleRuntimes", "LicenseInfo", "CompatibleArchitectures"):
            if v.get(key):
                out[key] = copy.deepcopy(v[key])
        return out

    def op_PublishLayerVersion(self, p):
        from .engine import NotSimulated, invalid
        content = p.get("Content") or {}
        if "ZipFile" not in content:
            if content:
                raise NotSimulated("lambda.PublishLayerVersion with content from S3 is not simulated")
            raise invalid("Invalid Layer Version content specified")
        self._layer_limits(p)
        raw = content["ZipFile"]
        raw = raw.encode() if isinstance(raw, str) else bytes(raw)
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                names = z.namelist()
        except (zipfile.BadZipFile, ValueError, OSError):
            raise invalid("Could not unzip uploaded file. Please check your file, then try to upload again.") from None
        if not names:
            raise invalid("Uploaded file must be a non-empty zip")
        name = self._layer_name(p["LayerName"])
        layer = self.layers.setdefault(name, {"next": 1, "versions": {}})
        sha = base64.b64encode(hashlib.sha256(raw).digest()).decode()
        self.code[sha] = raw
        number = layer["next"]
        layer["next"] += 1
        layer["versions"][number] = {"Version": number, "CodeSha256": sha, "CodeSize": len(raw),
                                     "Description": p.get("Description", ""), "CreatedDate": self._now(),
                                     "CompatibleRuntimes": p.get("CompatibleRuntimes"), "LicenseInfo": p.get("LicenseInfo"),
                                     "CompatibleArchitectures": p.get("CompatibleArchitectures")}
        return {**self._layer_view(name, layer["versions"][number]), "_status": 201}

    @staticmethod
    def _layer_limits(p: dict):
        from .engine import constraint
        runtimes, arches = p.get("CompatibleRuntimes"), p.get("CompatibleArchitectures")
        if runtimes is not None:
            shown = "[" + ", ".join(runtimes) + "]"
            if len(runtimes) > 15:
                raise constraint(shown, "compatibleRuntimes", "Member must have length less than or equal to 15")
            from .engine import RETIRED
            if any(r not in LAYER_RUNTIMES and r not in RETIRED for r in runtimes):   # deprecated ones are still taken
                raise constraint(shown, "compatibleRuntimes", "Member must satisfy enum value set: ["
                                 + ", ".join(LAYER_RUNTIMES) + "]")
        if arches is not None:
            shown = "[" + ", ".join(arches) + "]"
            if len(arches) > 2:
                raise constraint(shown, "compatibleArchitectures", "Member must have length less than or equal to 2")
            if any(a not in ("x86_64", "arm64") for a in arches):
                raise constraint(shown, "compatibleArchitectures", "Member must satisfy constraint: [Member must satisfy "
                                 "enum value set: [x86_64, arm64], Member must not be null]")
        if len(p.get("LicenseInfo") or "") > 512:
            raise constraint(p["LicenseInfo"], "licenseInfo", "Member must have length less than or equal to 512")
        if len(p.get("Description") or "") > 256:
            raise constraint(p["Description"], "description", "Member must have length less than or equal to 256")

    def op_GetLayerVersion(self, p):
        from .engine import invalid, not_found
        if p["VersionNumber"] < 1:
            raise invalid("Layer Version Cannot be less than 1")
        name = self._layer_name(p["LayerName"])
        v = (self.layers.get(name) or {"versions": {}})["versions"].get(p["VersionNumber"])
        if v is None:
            raise not_found(MISSING)
        return self._layer_view(name, v)

    def op_ListLayerVersions(self, p):
        name = self._layer_name(p["LayerName"])
        versions = (self.layers.get(name) or {"versions": {}})["versions"]
        runtime, arch = p.get("CompatibleRuntime"), p.get("CompatibleArchitecture")
        from .engine import RETIRED, constraint
        if runtime is not None and runtime not in LAYER_RUNTIMES and runtime not in RETIRED:
            raise constraint(runtime, "compatibleRuntime", "Member must satisfy enum value set: ["
                             + ", ".join(LAYER_RUNTIMES) + "]")
        chosen = [n for n in sorted(versions, reverse=True)       # a filter keeps the versions that name the value
                  if (runtime is None or runtime in (versions[n].get("CompatibleRuntimes") or []))
                  and (arch is None or arch in (versions[n].get("CompatibleArchitectures") or []))]
        return self._paged([self._layer_view(name, versions[n], listing=True) for n in chosen], p, "LayerVersions")

    def op_DeleteLayerVersion(self, p):
        name = self._layer_name(p["LayerName"])
        (self.layers.get(name) or {"versions": {}})["versions"].pop(p["VersionNumber"], None)
        return {"_status": 204}

    def _layers_for(self, arns: list) -> list:
        """The Layers of a function configuration, checked as Lambda checks them: [{"Arn", "CodeSize", "_sha"}]."""
        from .engine import constraint, invalid
        if any(not LAYER_ARN.fullmatch(a) for a in arns):
            raise constraint("[" + ", ".join(arns) + "]", "layers", LAYER_RULE)
        if len(arns) > 5:
            raise invalid("Cannot reference more than 5 layers.")
        seen = {}
        for a in arns:
            name = a.split(":")[6]
            if name in seen and seen[name] != a:
                raise invalid("Two different versions of the same layer are not allowed to be referenced in the same "
                              f"function. {seen[name]} and {a} are versions of the same layer.")
            seen[name] = a
        out = []
        for a in arns:
            name, number = a.split(":")[6], int(a.split(":")[7])
            v = (self.layers.get(name) or {"versions": {}})["versions"].get(number)
            if v is None:
                raise invalid(f"Layer version {a} does not exist.")
            out.append({"Arn": a, "CodeSize": v["CodeSize"], "_sha": v["CodeSha256"]})
        return out


class Streams:
    """InvokeWithResponseStream, provisioned concurrency configuration and event source mappings."""

    def op_InvokeWithResponseStream(self, p):
        """A Python function cannot stream: its whole response comes as one PayloadChunk, then InvokeComplete.
        InvocationType DryRun is not honoured by real Lambda here: the function runs."""
        out = self.op_Invoke({**p, "InvocationType": "RequestResponse"})
        body = out["Payload"].read()
        complete = {}
        if out.get("FunctionError"):        # the error document comes as the payload; the completion only names it
            complete = {"ErrorCode": out["FunctionError"], "ErrorDetails": ""}
        if p.get("LogType") == "Tail" and out.get("LogResult"):
            complete["LogResult"] = out["LogResult"]
        events = [{"PayloadChunk": {"Payload": body}}] + [{"InvokeComplete": complete}]
        return {"StatusCode": 200, "ExecutedVersion": out["ExecutedVersion"],
                "ResponseStreamContentType": "application/vnd.amazon.eventstream", "EventStream": events}

    # -- provisioned concurrency
    def _provisioned_target(self, p: dict) -> tuple:
        from .engine import invalid, not_found
        fn, q = self._find(p)
        q = p.get("Qualifier") or q
        if q == "$LATEST":
            raise invalid("Provisioned Concurrency Configs cannot be applied to unpublished function versions.")
        if q not in fn.versions and q not in fn.aliases:
            raise not_found("Function not found: " + self._arn(fn.name, q))
        return fn, q

    def op_PutProvisionedConcurrencyConfig(self, p):
        fn, q = self._provisioned_target(p)
        n = p["ProvisionedConcurrentExecutions"]
        fn.provisioned = getattr(fn, "provisioned", {})
        fn.provisioned[q] = {"RequestedProvisionedConcurrentExecutions": n, "AllocatedProvisionedConcurrentExecutions": n,
                             "AvailableProvisionedConcurrentExecutions": n, "Status": "READY", "LastModified": self._now()}
        return {"RequestedProvisionedConcurrentExecutions": n, "Status": "IN_PROGRESS",
                "LastModified": fn.provisioned[q]["LastModified"], "_status": 202}

    def op_GetProvisionedConcurrencyConfig(self, p):
        from .engine import LambdaError
        fn, q = self._provisioned_target(p)
        row = getattr(fn, "provisioned", {}).get(q)
        if row is None:
            raise LambdaError("ProvisionedConcurrencyConfigNotFoundException",
                              "No Provisioned Concurrency Config found for this function", 404)
        return dict(row)

    def op_DeleteProvisionedConcurrencyConfig(self, p):
        fn, q = self._provisioned_target(p)
        getattr(fn, "provisioned", {}).pop(q, None)
        return {"_status": 204}

    def op_ListProvisionedConcurrencyConfigs(self, p):
        fn, _ = self._find(p)
        rows = [{"FunctionArn": self._arn(fn.name, q), **row} for q, row in sorted(getattr(fn, "provisioned", {}).items())]
        return self._paged(rows, p, "ProvisionedConcurrencyConfigs")

    # -- event source mappings
    def op_CreateEventSourceMapping(self, p):
        from .engine import ACCOUNT, NotSimulated, constraint, invalid
        arn = p.get("EventSourceArn", "")
        if p.get("BatchSize") is not None and p["BatchSize"] > 10000:
            raise constraint(p["BatchSize"], "batchSize", "Member must have value less than or equal to 10000")
        kind = arn.split(":")[2] if arn.count(":") >= 5 else ""
        if kind == "sqs" and p.get("StartingPosition"):
            raise invalid("StartingPosition is not valid for SQS event sources.")
        if kind in ("dynamodb", "kinesis") and not p.get("StartingPosition"):
            raise invalid("1 validation error detected: Value null at 'startingPosition' failed to satisfy constraint: "
                          "Member must not be null.")
        fn, q = self._find(p)
        if kind == "sqs" and arn.split(":")[4] != ACCOUNT:
            raise invalid("Error occurred while ReceiveMessage. SQS Error Code: InvalidAddress. SQS Error Message: The "
                          f"address https://sqs.{arn.split(':')[3]}.amazonaws.com/ is not valid for this endpoint.")
        if kind != "sqs":
            raise NotSimulated("event source mappings other than SQS are not simulated")
        mapping = {"UUID": str(uuid.uuid4()), "BatchSize": p.get("BatchSize", 10),
                   "MaximumBatchingWindowInSeconds": p.get("MaximumBatchingWindowInSeconds", 0), "EventSourceArn": arn,
                   "FunctionArn": self._arn(fn.name, q), "LastModified": self._moment(), "State": "Creating",
                   "StateTransitionReason": "USER_INITIATED", "FunctionResponseTypes": list(p.get("FunctionResponseTypes") or [])}
        self.mappings[mapping["UUID"]] = mapping
        return {**copy.deepcopy(mapping), "_status": 202}

    def _mapping(self, uuid_: str) -> dict:
        from .engine import not_found
        if uuid_ not in self.mappings:
            raise not_found(MISSING)
        m = self.mappings[uuid_]
        if m["State"] == "Creating":
            m["State"] = "Enabled"
        return m

    def op_GetEventSourceMapping(self, p):
        return copy.deepcopy(self._mapping(p["UUID"]))

    def op_DeleteEventSourceMapping(self, p):
        m = self.mappings.pop(self._mapping(p["UUID"])["UUID"])
        return {**copy.deepcopy(m), "State": "Deleting", "_status": 202}

    def op_ListEventSourceMappings(self, p):
        rows = [copy.deepcopy(m) for m in self.mappings.values()
                if p.get("FunctionName") is None or m["FunctionArn"].split(":")[6] == self._split(p["FunctionName"])[0]]
        return self._paged(rows, p, "EventSourceMappings")
