"""Operations added in 0.3.0, as recorded on real Lambda (2026-12-07, features_0_3.json): layer versions by ARN and
their permissions, ListLayers, recursion and runtime management configs, and function code from S3."""
from __future__ import annotations

import json
import uuid

MISSING = "The resource you requested does not exist."
NO_POLICY = "No policy is associated with the given resource."
STALE = "The Revision Id provided does not match the latest Revision Id. Call the GetLayerPolicy API to retrieve the latest Revision Id"
NAME_PATTERN = (r"(arn:(aws[a-zA-Z-]*)?:lambda:)?((eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\d{1}:)?(\d{12}:)?"
                r"(function:)?([a-zA-Z0-9-_]+)")
RUNTIME_PATTERN = (r"((arn:(aws[a-zA-Z-]*):lambda:(eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\d{1}::runtime:.+)|"
                   r"(arn:(aws[a-zA-Z-]*):lambda:(eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\d{1}:\d{12}:runtime/"
                   r"[A-Za-z0-9_.-]{1,128}/version/[A-Za-z0-9_.-]{1,128}))")


class More:
    # ----------------------------------------------------------------------------------------- layer versions
    def _layer_version(self, name: str, number: int) -> dict:
        from .engine import not_found
        v = (self.layers.get(name) or {"versions": {}})["versions"].get(number)
        if v is None:
            raise not_found(MISSING)
        return v

    def op_GetLayerVersionByArn(self, p):
        parts = str(p["Arn"]).split(":")
        if len(parts) != 8 or parts[0] != "arn" or parts[2] != "lambda" or parts[5] != "layer" or \
                not (parts[7].isascii() and parts[7].isdigit()):
            from .engine import invalid
            raise invalid("Invalid Layer ARN")
        name, number = parts[6], int(parts[7])
        return self._layer_view(name, self._layer_version(name, number))

    def op_AddLayerVersionPermission(self, p):
        from .engine import LambdaError, constraint
        name = self._layer_name(p["LayerName"])
        v = self._layer_version(name, p["VersionNumber"])
        if p["Action"] != "lambda:GetLayerVersion":
            raise constraint(p["Action"], "action", "Member must satisfy regular expression pattern: "
                                                    "lambda:GetLayerVersion")
        import re
        if not re.fullmatch(r"[a-zA-Z0-9-_]+", str(p["StatementId"])):
            raise constraint(p["StatementId"], "statementId", "Member must satisfy regular expression pattern: ([a-zA-Z0-9-_]+)")
        policy = v.setdefault("_policy", {"Statement": [], "RevisionId": None})
        if p.get("RevisionId") and policy["Statement"] and p["RevisionId"] != policy["RevisionId"]:
            raise LambdaError("PreconditionFailedException", STALE, 412)   # only once a policy exists (recorded)
        if any(s["Sid"] == p["StatementId"] for s in policy["Statement"]):
            raise LambdaError("ResourceConflictException", f"The statement id ({p['StatementId']}) provided already "
                              "exists. Please provide a new statement id, or remove the existing statement.", 409)
        statement = {"Sid": p["StatementId"], "Effect": "Allow", "Principal": p["Principal"], "Action": p["Action"],
                     "Resource": self._layer_arn(name, v["Version"])}
        if p.get("OrganizationId"):
            statement["Condition"] = {"StringEquals": {"aws:PrincipalOrgID": p["OrganizationId"]}}
        policy["Statement"].append(statement)
        policy["RevisionId"] = str(uuid.uuid4())
        return {"Statement": json.dumps(statement, separators=(",", ":")), "RevisionId": policy["RevisionId"],
                "_status": 201}

    def op_GetLayerVersionPolicy(self, p):
        from .engine import not_found
        v = self._layer_version(self._layer_name(p["LayerName"]), p["VersionNumber"])
        policy = v.get("_policy")
        if not policy or not policy["Statement"]:
            raise not_found(NO_POLICY)
        doc = {"Version": "2012-10-17", "Id": "default", "Statement": policy["Statement"]}
        return {"Policy": json.dumps(doc, separators=(",", ":")), "RevisionId": policy["RevisionId"]}

    def op_RemoveLayerVersionPermission(self, p):
        from .engine import LambdaError, not_found
        v = self._layer_version(self._layer_name(p["LayerName"]), p["VersionNumber"])
        policy = v.get("_policy") or {"Statement": []}
        if p.get("RevisionId") and policy["Statement"] and p["RevisionId"] != policy.get("RevisionId"):
            raise LambdaError("PreconditionFailedException", STALE, 412)
        kept = [s for s in policy["Statement"] if s["Sid"] != p["StatementId"]]
        if len(kept) == len(policy["Statement"]):
            raise not_found(NO_POLICY)
        policy["Statement"] = kept
        policy["RevisionId"] = str(uuid.uuid4())
        return {"_status": 204}

    def op_ListLayers(self, p):
        """The layers with at least one version; LatestMatchingVersion is the newest that fits the filters."""
        runtime, arch = p.get("CompatibleRuntime"), p.get("CompatibleArchitecture")
        rows = []
        for name in sorted(self.layers):
            versions = self.layers[name]["versions"]
            fits = [n for n in sorted(versions, reverse=True)
                    if (runtime is None or runtime in (versions[n].get("CompatibleRuntimes") or []))
                    and (arch is None or arch in (versions[n].get("CompatibleArchitectures") or []))]
            if fits:
                latest = self._layer_view(name, versions[fits[0]], listing=True)
                rows.append({"LayerName": name, "LayerArn": self._layer_arn(name), "LatestMatchingVersion": latest})
        return self._paged(rows, p, "Layers")

    # ------------------------------------------------------------------------ recursion, runtime management
    def _plain_function(self, p: dict):
        from .engine import constraint, not_found
        name, qualifier = self._split(p["FunctionName"])
        if qualifier is not None:                    # recursion configs take no qualifier (recorded)
            raise constraint(p["FunctionName"], "functionName", "Member must satisfy regular expression pattern: " + NAME_PATTERN)
        fn = self.functions.get(name)
        if fn is None:
            raise not_found(MISSING)
        return fn

    def op_GetFunctionRecursionConfig(self, p):
        return {"RecursiveLoop": getattr(self._plain_function(p), "recursive_loop", "Terminate")}

    def op_PutFunctionRecursionConfig(self, p):
        from .engine import constraint
        fn = self._plain_function(p)
        if p["RecursiveLoop"] not in ("Terminate", "Allow"):
            raise constraint(p["RecursiveLoop"], "recursiveLoop", "Member must satisfy enum value set: [Terminate, Allow]")
        fn.recursive_loop = p["RecursiveLoop"]
        return {"RecursiveLoop": fn.recursive_loop}

    def _runtime_target(self, p: dict):
        """(function, qualifier): a qualifier ($LATEST or a version) must exist and is shown in FunctionArn (recorded)."""
        fn, q = self._find(p)
        if q is not None:
            self._config(fn, q)
        return fn, q

    def op_GetRuntimeManagementConfig(self, p):
        fn, q = self._runtime_target(p)
        out = {"UpdateRuntimeOn": getattr(fn, "runtime_update", "Auto")}
        if getattr(fn, "runtime_arn", None):
            out["RuntimeVersionArn"] = fn.runtime_arn
        return {**out, "FunctionArn": self._arn(fn.name, q)}

    def op_PutRuntimeManagementConfig(self, p):
        import re

        from .engine import constraint, invalid
        fn, q = self._runtime_target(p)
        mode = p["UpdateRuntimeOn"]
        if p.get("RuntimeVersionArn") and not re.fullmatch(RUNTIME_PATTERN, p["RuntimeVersionArn"]):
            raise constraint(p["RuntimeVersionArn"], "runtimeVersionArn",
                             "Member must satisfy regular expression pattern: " + RUNTIME_PATTERN)
        if mode not in ("Auto", "Manual", "FunctionUpdate"):
            raise constraint(mode, "updateRuntimeOn", "Member must satisfy enum value set: [Auto, Manual, FunctionUpdate]")
        if mode == "Manual" and not p.get("RuntimeVersionArn"):     # from the documentation, not recorded
            raise invalid("RuntimeVersionArn must be provided when UpdateRuntimeOn is Manual.")
        if mode != "Manual" and p.get("RuntimeVersionArn"):
            raise invalid("RuntimeVersionArn can only be provided when UpdateRuntimeOn is Manual.")
        fn.runtime_update, fn.runtime_arn = mode, p.get("RuntimeVersionArn")
        out = {"UpdateRuntimeOn": mode, "FunctionArn": self._arn(fn.name, q)}
        if fn.runtime_arn:
            out["RuntimeVersionArn"] = fn.runtime_arn
        return out

    # --------------------------------------------------------------------------------------- code from S3
    def _code_from_s3(self, code: dict) -> bytes:
        """S3Bucket + S3Key (+ S3ObjectVersion), read through a boto3 S3 client: `sim.engine.s3`, or boto3.client("s3")
        at call time (aws-s3-simulator answers it when it runs). Errors as recorded."""
        from .engine import invalid
        if not code.get("S3Bucket") or not code.get("S3Key"):
            raise invalid("S3 Bucket and Key are required for uploading with S3 parameters.")
        s3 = getattr(self, "s3", None)
        if s3 is None:
            import boto3
            s3 = boto3.client("s3")
        kw = {"Bucket": code["S3Bucket"], "Key": code["S3Key"]}
        if code.get("S3ObjectVersion"):
            kw["VersionId"] = code["S3ObjectVersion"]
        try:
            return s3.get_object(**kw)["Body"].read()
        except Exception as e:  # noqa: BLE001
            response = getattr(e, "response", None)
            err = response.get("Error", {}) if isinstance(response, dict) else {}
            raise invalid(f"Error occurred while GetObject. S3 Error Code: {err.get('Code', 'InternalError')}. "
                          f"S3 Error Message: {err.get('Message', str(e))}") from None
