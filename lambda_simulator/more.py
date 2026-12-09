"""Operations added in 0.3.0, as recorded on real Lambda (2026-12-07, features_0_3.json): recursion and runtime
management configs, and function code from S3. Those of layers are in layers.py."""
from __future__ import annotations

import re

from .common import MISSING, constraint, invalid, not_found

NAME_PATTERN = (r"(arn:(aws[a-zA-Z-]*)?:lambda:)?((eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\d{1}:)?(\d{12}:)?"
                r"(function:)?([a-zA-Z0-9-_]+)")
RUNTIME_PATTERN = (r"((arn:(aws[a-zA-Z-]*):lambda:(eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\d{1}::runtime:.+)|"
                   r"(arn:(aws[a-zA-Z-]*):lambda:(eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\d{1}:\d{12}:runtime/"
                   r"[A-Za-z0-9_.-]{1,128}/version/[A-Za-z0-9_.-]{1,128}))")


class More:
    # ------------------------------------------------------------------------ recursion, runtime management
    def _plain_function(self, p: dict):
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
