"""Layers: their versions and the versions' permissions, ListLayers, and the layers of a function configuration."""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import re
import uuid
import zipfile
from typing import Optional

from .common import (
    ACCOUNT,
    MISSING,
    RETIRED,
    LambdaError,
    NotSimulated,
    constraint,
    invalid,
    not_found,
    policy_document,
)

LAYER_RUNTIMES = ("nodejs20.x", "python3.14", "provided.al2023", "python3.15", "python3.12", "python3.13", "nodejs24.x",
                  "nodejs22.x", "nodejs26.x", "java25", "python3.10", "python3.11", "java21", "ruby3.3", "ruby3.4",
                  "ruby4.0", "ruby3.2", "python3.8", "python3.9", "java17.al2023", "java17", "nodejs16.x", "dotnet10",
                  "dotnet8", "java8.al2023", "java11", "dotnet6", "nodejs18.x", "provided.al2", "java8.al2",
                  "java11.al2023")      # in the order real Lambda lists them (recorded 2026-12-05)
LAYER_ARN = re.compile(r"arn:(aws[a-zA-Z-]*)?:lambda:[a-z0-9-]+:\d{12}:layer:([a-zA-Z0-9-_]+):([0-9]+)")
LAYER_NAME = r"(arn:[a-zA-Z0-9-]+:lambda:[a-zA-Z0-9-]+:\d{12}:layer:[a-zA-Z0-9-_]+)|[a-zA-Z0-9-_]+"
LAYER_RULE = ("Member must satisfy constraint: [Member must have length less than or equal to 2048, Member must have "
              "length greater than or equal to 1, Member must satisfy regular expression pattern: ((arn:(aws[a-zA-Z-]*)?"
              ":lambda:(eusc-)?[a-z]{2}((-gov)|(-iso([a-z]?)))?-[a-z]+-\\d{1}:\\d{12}:layer:[a-zA-Z0-9-_]+:[0-9]+)|"
              "(arn:[a-zA-Z0-9-]+:lambda:::awslayer:[a-zA-Z0-9-_]+)), Member must not be null]")
NO_POLICY = "No policy is associated with the given resource."
STALE = "The Revision Id provided does not match the latest Revision Id. Call the GetLayerPolicy API to retrieve the latest Revision Id"


class Layers:
    def _versions(self, name: str) -> dict:
        """The versions of a layer by number; none for a layer that was never published."""
        return (self.layers.get(name) or {"versions": {}})["versions"]

    @staticmethod
    def _fitting(versions: dict, runtime: Optional[str], arch: Optional[str]) -> list:
        """The version numbers, newest first, that name the runtime and the architecture asked for (None: any)."""
        return [n for n in sorted(versions, reverse=True)
                if (runtime is None or runtime in (versions[n].get("CompatibleRuntimes") or []))
                and (arch is None or arch in (versions[n].get("CompatibleArchitectures") or []))]

    def _layer_version(self, name: str, number: int) -> dict:
        v = self._versions(name).get(number)
        if v is None:
            raise not_found(MISSING)
        return v

    def op_GetLayerVersionByArn(self, p):
        parts = str(p["Arn"]).split(":")
        if len(parts) != 8 or parts[0] != "arn" or parts[2] != "lambda" or parts[5] != "layer" or \
                not (parts[7].isascii() and parts[7].isdigit()):
            raise invalid("Invalid Layer ARN")
        name, number = parts[6], int(parts[7])
        return self._layer_view(name, self._layer_version(name, number))

    def op_AddLayerVersionPermission(self, p):
        name = self._layer_name(p["LayerName"])
        v = self._layer_version(name, p["VersionNumber"])
        if p["Action"] != "lambda:GetLayerVersion":
            raise constraint(p["Action"], "action", "Member must satisfy regular expression pattern: "
                                                    "lambda:GetLayerVersion")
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
        v = self._layer_version(self._layer_name(p["LayerName"]), p["VersionNumber"])
        policy = v.get("_policy")
        if not policy or not policy["Statement"]:
            raise not_found(NO_POLICY)
        return policy_document(policy)

    def op_RemoveLayerVersionPermission(self, p):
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
            fits = self._fitting(versions, runtime, arch)
            if fits:
                latest = self._layer_view(name, versions[fits[0]], listing=True)
                rows.append({"LayerName": name, "LayerArn": self._layer_arn(name), "LatestMatchingVersion": latest})
        return self._paged(rows, p, "Layers")

    def _layer_arn(self, name: str, version: Optional[int] = None) -> str:
        return f"arn:aws:lambda:{self.region}:{ACCOUNT}:layer:{name}" + (f":{version}" if version is not None else "")

    @staticmethod
    def _layer_name(ref: str) -> str:
        if not re.fullmatch(LAYER_NAME, ref):
            raise constraint(ref, "layerName", "Member must satisfy regular expression pattern: " + LAYER_NAME)
        return ref.split(":")[-1]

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
        runtimes, arches = p.get("CompatibleRuntimes"), p.get("CompatibleArchitectures")
        if runtimes is not None:
            shown = "[" + ", ".join(runtimes) + "]"
            if len(runtimes) > 15:
                raise constraint(shown, "compatibleRuntimes", "Member must have length less than or equal to 15")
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
        if p["VersionNumber"] < 1:
            raise invalid("Layer Version Cannot be less than 1")
        name = self._layer_name(p["LayerName"])
        return self._layer_view(name, self._layer_version(name, p["VersionNumber"]))

    def op_ListLayerVersions(self, p):
        name = self._layer_name(p["LayerName"])
        versions = self._versions(name)
        runtime, arch = p.get("CompatibleRuntime"), p.get("CompatibleArchitecture")
        if runtime is not None and runtime not in LAYER_RUNTIMES and runtime not in RETIRED:
            raise constraint(runtime, "compatibleRuntime", "Member must satisfy enum value set: ["
                             + ", ".join(LAYER_RUNTIMES) + "]")
        chosen = self._fitting(versions, runtime, arch)          # a filter keeps the versions that name the value
        return self._paged([self._layer_view(name, versions[n], listing=True) for n in chosen], p, "LayerVersions")

    def op_DeleteLayerVersion(self, p):
        name = self._layer_name(p["LayerName"])
        self._versions(name).pop(p["VersionNumber"], None)
        return {"_status": 204}

    def _layers_for(self, arns: list) -> list:
        """The Layers of a function configuration, checked as Lambda checks them: [{"Arn", "CodeSize", "_sha"}]."""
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
            v = self._versions(name).get(number)
            if v is None:
                raise invalid(f"Layer version {a} does not exist.")
            out.append({"Arn": a, "CodeSize": v["CodeSize"], "_sha": v["CodeSha256"]})
        return out
