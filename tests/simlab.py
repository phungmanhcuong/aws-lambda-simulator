"""Scenario runner, recorder, masker and scorer shared by the service simulators.

A scenario is data: {"name", "service", "resources": {"b1": "bucket"}, "steps": [{"op": "PutObject", "params": {...}}]}.
Placeholders in params: "${b1}" (a resource name), "${3.UploadId}" (a value from step 3's response, 0-based),
{"$bytes": "text"}, {"$repeat": {"text": "ab", "times": 1000}}. A step may be {"sleep": seconds} or
{"advance": seconds} (simulated clock; real targets sleep).
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

import botocore.exceptions
from botocore import xform_name

REGION = "ap-southeast-1"
PREFIX = "simtest-"
ALLOWED = {
    "s3": {"CreateBucket", "DeleteBucket", "HeadBucket", "GetBucketLocation", "PutObject", "GetObject", "HeadObject",
           "DeleteObject", "DeleteObjects", "CopyObject", "ListObjectsV2", "ListObjects", "CreateMultipartUpload",
           "UploadPart", "CompleteMultipartUpload", "AbortMultipartUpload", "ListParts", "ListMultipartUploads",
           "PutBucketVersioning", "GetBucketVersioning", "ListObjectVersions", "PutObjectTagging", "GetObjectTagging",
           "DeleteObjectTagging", "GetObjectAttributes", "PutBucketTagging", "GetBucketTagging", "DeleteBucketTagging",
           # 0.2.0: bucket configurations on the scenario's own bucket (policies in scenarios only deny)
           "UploadPartCopy", "PutBucketPolicy", "GetBucketPolicy", "DeleteBucketPolicy", "PutBucketCors",
           "GetBucketCors", "DeleteBucketCors", "PutBucketLifecycleConfiguration", "GetBucketLifecycleConfiguration",
           "DeleteBucketLifecycle", "PutBucketEncryption", "GetBucketEncryption", "DeleteBucketEncryption",
           "PutPublicAccessBlock", "GetPublicAccessBlock", "DeletePublicAccessBlock", "PutBucketOwnershipControls",
           "GetBucketOwnershipControls", "DeleteBucketOwnershipControls"},
}
# pass 5 (0.3.0): bucket listing by the scenario's prefix, ACLs on the scenario's own buckets
ALLOWED["s3"] |= {"ListBuckets", "GetBucketAcl", "PutBucketAcl", "GetObjectAcl", "PutObjectAcl"}
ALLOWED["dynamodb"] = {"CreateTable", "DeleteTable", "DescribeTable", "ListTables", "PutItem", "GetItem", "DeleteItem",
                       "UpdateItem", "Query", "Scan", "BatchWriteItem", "BatchGetItem", "TransactWriteItems",
                       "TransactGetItems", "UpdateTimeToLive", "DescribeTimeToLive"}
ALLOWED["sqs"] = {"CreateQueue", "DeleteQueue", "GetQueueUrl", "GetQueueAttributes", "SetQueueAttributes", "SendMessage",
                  "SendMessageBatch", "ReceiveMessage", "DeleteMessage", "DeleteMessageBatch", "ChangeMessageVisibility",
                  "ChangeMessageVisibilityBatch", "PurgeQueue", "ListQueues", "TagQueue", "UntagQueue", "ListQueueTags",
                  "ListDeadLetterSourceQueues"}
ALLOWED["lambda"] = {"CreateFunction", "GetFunction", "GetFunctionConfiguration", "UpdateFunctionCode",
                     "UpdateFunctionConfiguration", "DeleteFunction", "PublishVersion", "ListVersionsByFunction",
                     "CreateAlias", "GetAlias", "UpdateAlias", "DeleteAlias", "ListAliases", "Invoke",
                     "PutFunctionConcurrency", "GetFunctionConcurrency", "DeleteFunctionConcurrency",
                     "TagResource", "UntagResource", "ListTags"}
# pass 5 (0.3.0): layer APIs by ARN and permissions, recursion and runtime management configs
ALLOWED["lambda"] |= {"ListLayers", "GetLayerVersionByArn", "AddLayerVersionPermission", "RemoveLayerVersionPermission",
                      "GetLayerVersionPolicy", "GetFunctionRecursionConfig", "PutFunctionRecursionConfig",
                      "GetRuntimeManagementConfig", "PutRuntimeManagementConfig", "DeleteLayerVersion"}
# pass 5 (0.3.0): tags, point-in-time recovery settings
ALLOWED["dynamodb"] |= {"TagResource", "UntagResource", "ListTagsOfResource", "DescribeContinuousBackups",
                         "UpdateContinuousBackups"}
ALLOWED["dynamodb"] |= {"UpdateTable", "ExecuteStatement", "BatchExecuteStatement", "ExecuteTransaction",
                        "DescribeStream", "GetShardIterator", "GetRecords", "ListStreams"}
STREAM_OPS = ("DescribeStream", "GetShardIterator", "GetRecords", "ListStreams")      # sent with the dynamodbstreams client
ALLOWED["lambda"] |= {"PutFunctionEventInvokeConfig", "GetFunctionEventInvokeConfig", "UpdateFunctionEventInvokeConfig",
                      "DeleteFunctionEventInvokeConfig", "ListFunctionEventInvokeConfigs", "CreateFunctionUrlConfig",
                      "GetFunctionUrlConfig", "UpdateFunctionUrlConfig", "DeleteFunctionUrlConfig", "ListFunctionUrlConfigs",
                      "AddPermission", "RemovePermission", "GetPolicy", "PublishLayerVersion", "GetLayerVersion",
                      "ListLayerVersions", "DeleteLayerVersion", "CreateEventSourceMapping", "ListEventSourceMappings",
                      "GetFunctionCodeSigningConfig", "InvokeWithResponseStream", "PutProvisionedConcurrencyConfig",
                      "GetProvisionedConcurrencyConfig", "DeleteProvisionedConcurrencyConfig",
                      "ListProvisionedConcurrencyConfigs", "GetEventSourceMapping", "DeleteEventSourceMapping",
                      "UpdateEventSourceMapping"}
ALLOWED["sqs"] |= {"StartMessageMoveTask", "ListMessageMoveTasks", "CancelMessageMoveTask", "AddPermission",
                   "RemovePermission"}
NAME_PARAMS = {"s3": ("Bucket",), "dynamodb": ("TableName",), "sqs": ("QueueName",), "lambda": ()}
WAIT_FOR_STATE = {"on": False}      # the recorder turns this on for an emulator that is asynchronous too
ROLE = {"arn": "arn:aws:iam::123456789012:role/simtest-lambda-basic"}      # the recorder sets the real role's ARN


def zip_bytes(files: dict) -> bytes:
    """A zip with fixed dates and modes, so the same sources give the same bytes (and CodeSha256) everywhere."""
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(files):
            info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, files[name])
    return buf.getvalue()


class NotAllowed(Exception):
    pass


def _resolve(value, names: dict, results: list):
    if isinstance(value, str):
        def sub(m):
            key = m.group(1)
            if key in names:
                return names[key]
            idx, _, path = key.partition(".")
            cur = results[int(idx)]
            for part in path.split("."):
                cur = cur[int(part)] if isinstance(cur, list) else cur[part]
            return cur if isinstance(cur, str) else json.dumps(cur)
        whole = re.fullmatch(r"\$\{([^}]+)\}", value)
        if whole and whole.group(1) not in names:          # keep the type of a referenced value
            idx, _, path = whole.group(1).partition(".")
            cur = results[int(idx)]
            for part in path.split("."):
                cur = cur[int(part)] if isinstance(cur, list) else cur[part]
            return cur
        return re.sub(r"\$\{([^}]+)\}", sub, value)
    if isinstance(value, dict):
        if set(value) == {"$bytes"}:
            return value["$bytes"].encode()
        if set(value) == {"$repeat"}:
            return (value["$repeat"]["text"] * value["$repeat"]["times"]).encode()
        if set(value) == {"$zip"}:
            return zip_bytes(value["$zip"])
        if set(value) == {"$b64"}:
            return base64.b64decode(value["$b64"])
        return {_resolve(k, names, results): _resolve(v, names, results) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, names, results) for v in value]
    return value


def _check_tables(params, allowed: set):
    """Every table a DynamoDB call names (also inside batch and transact requests) must belong to the scenario."""
    found = set()
    if params.get("ResourceArn") is not None:             # pass 5: tagging names the table by ARN
        found.add(str(params["ResourceArn"]).split(":table/", 1)[-1].split("/")[0])
    arn = lambda n: str(n).split(":table/", 1)[1].split("/")[0] if ":table/" in str(n) else n   # noqa: E731
    for key in ("RequestItems",):
        found |= {arn(k) for k in (params.get(key) or {}).keys()}
    for item in params.get("TransactItems") or []:
        for action in item.values():
            if isinstance(action, dict) and "TableName" in action:
                found.add(arn(action["TableName"]))
    statements = [params["Statement"]] if "Statement" in params else []
    statements += [s.get("Statement", "") for s in (params.get("Statements") or []) + (params.get("TransactStatements") or [])]
    for text in statements:                                   # PartiQL names its table inside the statement
        named = re.findall(r'(?i)\b(?:FROM|INTO|UPDATE)\s+"([^"]+)"', str(text))
        if not named:
            raise NotAllowed("a PartiQL statement must name its table in double quotes")
        found |= {n.split(".")[0] for n in named}
    if "StreamArn" in params and not any(f":table/{n}/stream/" in str(params["StreamArn"]) for n in allowed):
        raise NotAllowed("StreamArn is not a stream of this scenario")
    bad = [t for t in found if t not in allowed and not str(t).startswith(PREFIX)]
    if bad:
        raise NotAllowed(f"table {bad[0]!r} is not a resource of this scenario")


def _plain(value, limit: int = 200):
    """A response as JSON data: dates and bodies in a form that can be compared."""
    if isinstance(value, dict):
        return {k: _plain(v, 3000 if k == "Payload" else 200) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (datetime.datetime, datetime.date)):
        return "<date>"
    if type(value).__name__ == "EventStream":          # InvokeWithResponseStream: the events, in order
        return [_plain(e) for e in value]
    if hasattr(value, "read"):
        value = value.read()
    if isinstance(value, (bytes, bytearray)):
        out = {"$len": len(value), "$md5": hashlib.md5(value).hexdigest()}
        if len(value) <= limit:
            try:
                out["$text"] = bytes(value).decode()
            except UnicodeDecodeError:
                pass
        return out
    return value


def _owned(names: dict) -> list:
    """The resource names of a scenario: not the role ARN or the account id, which are filled in for references."""
    return [v for k, v in names.items() if k not in ("role", "account")]


def _http_fetch(method: str, url: str, body, headers: dict):
    """A plain HTTP request (real targets): status, headers, body bytes; HTTP errors are results."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def client_in(client, region: str, config=None):
    """A client of the same service and credentials in another region (cached on the client)."""
    import boto3
    cache = client.__dict__.setdefault("_region_clients", {})
    if config is not None or region not in cache:
        creds = client._request_signer._credentials
        kw = {"region_name": region, **({"config": config} if config is not None else {})}
        if creds is not None:
            kw.update(aws_access_key_id=creds.access_key, aws_secret_access_key=creds.secret_key,
                      aws_session_token=creds.token)
        made = boto3.session.Session().client(client.meta.service_model.service_name, **kw)
        if config is not None:
            return made
        cache[region] = made
    return cache[region]


def run(scenario: dict, client, real: bool = False, clock=None, run_id: str = "") -> dict:
    """Run a scenario on a client; returns {"name", "steps": [{"op", "ok", "response"} | {"op", "error"}]} unmasked
    plus the names used. `real`: sleeps really and the calls are checked against the allow-list."""
    service = scenario["service"]
    run_id = run_id or uuid.uuid4().hex[:10]
    names = {k: f"{PREFIX}{run_id}-{k}".lower() + (".fifo" if kind == "fifo" else "")
             for k, kind in scenario.get("resources", {}).items()}
    if service == "lambda":
        names["role"] = ROLE["arn"]
    results, steps = [], []
    for step in scenario["steps"]:
        if "sleep" in step or "advance" in step:
            secs = float(step.get("sleep", step.get("advance")))
            if real or clock is None or "sleep" in step and clock is None:
                time.sleep(secs)
            else:
                clock.advance(secs)
            results.append({})
            steps.append({"wait": secs})
            continue
        if "presign" in step:            # pass 5: a presigned URL made by the client (no call), as {"url": ...}
            ps = step["presign"]
            if ps["op"] not in ALLOWED[service]:
                raise NotAllowed(f"presign {ps['op']} is not on the allow-list")
            params = _resolve(ps.get("params", {}), names, results)
            if service == "s3" and params.get("Bucket") not in _owned(names):
                raise NotAllowed("presign: not a bucket of this scenario")
            from botocore.config import Config
            signer = client.__dict__.get("_presign_client")
            if signer is None:                # regional SigV4 URLs, as current SDKs make them (no global-endpoint 307)
                signer = client.__dict__["_presign_client"] = client_in(client, client.meta.region_name, Config(
                    signature_version="s3v4", s3={"addressing_style": "virtual"}))
            url = signer.generate_presigned_url(xform_name(ps["op"]), Params=params, ExpiresIn=ps.get("expires", 60),
                                                HttpMethod=ps.get("method"))
            results.append({"url": url})
            steps.append({"op": "presign:" + ps["op"], "ok": True, "status": None, "response": {}})
            continue
        if "http" in step:               # pass 5: fetch a presigned URL over HTTP (real) or through the simulator
            h = _resolve(step["http"], names, results)
            if not any(n in h["url"] for n in _owned(names)):
                raise NotAllowed("http: not a URL of this scenario")
            body = h.get("body", "").encode() if h.get("body") is not None else None
            fetch = client.__dict__.get("_http") or _http_fetch
            sent = dict(h.get("headers") or {})
            if body is not None and not any(k.lower() == "content-type" for k in sent):
                sent["Content-Type"] = "application/x-www-form-urlencoded"     # what urllib adds to a body by itself
            status, headers, raw = fetch(h["method"], h["url"], body, sent)
            out = {"status": status}
            for k in ("ETag", "Content-Type", "Content-Length"):
                v = {a.lower(): b for a, b in headers.items()}.get(k.lower())
                if v is not None and not (k == "Content-Type" and status >= 300):
                    out[k] = v
            text = raw.decode("utf-8", "replace")
            if status >= 300 and "<Code>" in text:
                out["Code"] = re.search(r"<Code>(.*?)</Code>", text).group(1)
                m = re.search(r"<Message>(.*?)</Message>", text)
                out["Message"] = m.group(1) if m else None
            elif h["method"] in ("GET",):
                out["Body"] = text
            results.append(out)
            steps.append({"op": "http:" + h["method"], "ok": True, "status": None, "response": out})   # compared by value
            continue
        op = step["op"]
        if op not in ALLOWED[service]:
            raise NotAllowed(f"{service}.{op} is not on the allow-list")
        try:
            params = _resolve(step.get("params", {}), names, results)
        except (KeyError, IndexError, ValueError, TypeError) as e:
            # a reference to a field an earlier step did not return: the same on every target
            results.append({})
            steps.append({"op": op, "ok": False, "status": None,
                          "error": {"Code": "<unresolved-reference>", "Message": str(e)[:80]}})
            continue
        for key in NAME_PARAMS[service]:
            given = str(params.get(key, ""))
            if service == "dynamodb" and re.fullmatch(r"arn:aws:dynamodb:[a-z0-9-]+:\d{12}:table/[^/]+", given):
                given = given.rsplit("/", 1)[1]              # a table may be named by its ARN
            if key in params and given not in _owned(names) and not given.startswith(PREFIX):
                raise NotAllowed(f"{op}: {key}={params[key]!r} is not a resource of this scenario")
        if service == "s3" and op == "ListBuckets" and not any(str(params.get("Prefix", "")).startswith(n)
                                                                for n in _owned(names)):
            raise NotAllowed("ListBuckets needs a Prefix of this scenario")
        if service == "s3" and op == "CreateBucket" and "CreateBucketConfiguration" not in params and not step.get("region"):
            params["CreateBucketConfiguration"] = {"LocationConstraint": REGION}
        if service == "dynamodb":
            _check_tables(params, set(names.values()))
        if service == "lambda":
            target = str(params.get("FunctionName") or params.get("Resource") or params.get("LayerName")
                         or params.get("Arn") or "")
            if op == "ListLayers":                       # lists the account's layers: read-only, no target
                target = next(n for k, n in names.items() if k != "role")
            if "EventSourceArn" in params and PREFIX not in str(params["EventSourceArn"]):
                raise NotAllowed("an event source must be a simtest- resource")
            if op in ("GetEventSourceMapping", "DeleteEventSourceMapping") and \
                    params.get("UUID") == "00000000-0000-0000-0000-000000000000":
                target = next(n for k, n in names.items() if k != "role")      # a mapping that does not exist
            if not any(n in target for k, n in names.items() if k != "role"):
                raise NotAllowed(f"{op}: {target!r} is not a function of this scenario")
        if service == "sqs":
            for key in ("SourceArn", "DestinationArn"):           # message move tasks name queues by ARN
                if params.get(key) is not None and not any(str(params[key]).endswith(":" + n) for n in _owned(names)):
                    raise NotAllowed(f"{op}: {key} {params[key]!r} is not a queue of this scenario")
            url = params.get("QueueUrl")
            if url is not None and not any(str(url).rstrip("/").endswith("/" + n) for n in _owned(names)):
                raise NotAllowed(f"{op}: QueueUrl {url!r} is not a queue of this scenario")
            if op == "ListQueues" and not str(params.get("QueueNamePrefix", "")).startswith(PREFIX):
                raise NotAllowed("ListQueues needs a QueueNamePrefix of this scenario")
        try:
            if op == "ListStreams" and params.get("TableName") not in names.values():
                raise NotAllowed("ListStreams needs a TableName of this scenario")
            sender = client.__dict__.get("_streams_client", client) if op in STREAM_OPS else client
            if step.get("region"):                       # pass 5: a step may run in another region
                sender = client_in(sender, step["region"])
            resp = getattr(sender, xform_name(op))(**params)
            meta = resp.pop("ResponseMetadata", {})
            plain = _plain(resp)
            results.append(plain)
            if service == "sqs" and op == "CreateQueue" and "account" not in names and \
                    "${account}" in json.dumps(scenario["steps"]):
                names["account"] = str(plain.get("QueueUrl", "")).rstrip("/").split("/")[-2]   # for "${account}"
            steps.append({"op": op, "ok": True, "status": meta.get("HTTPStatusCode"), "response": plain})
            if (real or WAIT_FOR_STATE["on"]) and service == "lambda" and op in ("CreateFunction", "UpdateFunctionCode",
                                                       "UpdateFunctionConfiguration", "PublishVersion"):
                fn = params["FunctionName"]         # a function is Pending / InProgress for a moment: wait it out
                for _ in range(120):
                    c = client.get_function_configuration(FunctionName=fn)
                    if c.get("State") != "Pending" and c.get("LastUpdateStatus") != "InProgress":
                        break
                    time.sleep(0.5)
            if real and service == "dynamodb" and op == "UpdateTable":
                for _ in range(450):                        # an index is built or removed in the background: wait it out
                    d = sender.describe_table(TableName=params["TableName"])["Table"]
                    if d["TableStatus"] == "ACTIVE" and all(g.get("IndexStatus") == "ACTIVE"
                                                            for g in d.get("GlobalSecondaryIndexes") or []):
                        break
                    time.sleep(4)
            if real and service == "dynamodb" and op in ("CreateTable", "DeleteTable"):
                sender.get_waiter("table_exists" if op == "CreateTable" else "table_not_exists").wait(
                    TableName=params["TableName"], WaiterConfig={"Delay": 2, "MaxAttempts": 60})
        except botocore.exceptions.ClientError as e:
            err = e.response.get("Error", {})
            results.append({})
            steps.append({"op": op, "ok": False, "status": e.response.get("ResponseMetadata", {}).get("HTTPStatusCode"),
                          "error": {"Code": err.get("Code"), "Message": err.get("Message")}})
        except (botocore.exceptions.ParamValidationError, botocore.exceptions.BotoCoreError) as e:
            results.append({})
            steps.append({"op": op, "ok": False, "status": None,
                          "error": {"Code": type(e).__name__, "Message": str(e)[:300]}})
        except Exception as e:  # noqa: BLE001  (an emulator that crashes is a result, not a reason to stop)
            if real:
                raise
            results.append({})
            steps.append({"op": op, "ok": False, "status": None,
                          "error": {"Code": f"<crash:{type(e).__name__}>", "Message": str(e)[:200]}})
    return {"name": scenario["name"], "service": service, "names": names, "steps": steps}


# ------------------------------------------------------------------------------------------------- masking
SYMBOLS = ("TaskHandle", "ShardId", "ShardIterator", "NextShardIterator", "eventID", "StartingSequenceNumber", "EndingSequenceNumber",
           "LatestStreamLabel", "StreamLabel", "NextMarker", "NextToken", "RevisionId", "MessageId", "ReceiptHandle", "SequenceNumber", "TableId", "VersionId", "UploadId", "NextContinuationToken", "ContinuationToken", "NextVersionIdMarker",
           "NextUploadIdMarker", "UploadIdMarker", "VersionIdMarker", "SourceVersionId", "CopySourceVersionId",
           "DeleteMarkerVersionId")
OWNER = ("ID", "DisplayName")
TIMES = ("StartedTimestamp", "SentTimestamp", "ApproximateFirstReceiveTimestamp", "CreatedTimestamp", "LastModifiedTimestamp")
ACCOUNT = re.compile(r"\b\d{12}\b")
UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


def mask(record: dict) -> dict:
    """Names back to placeholders, opaque ids numbered by first appearance, owners and account ids hidden."""
    names = {v: "${" + k + "}" for k, v in record["names"].items()}
    seen: dict = {}

    def text(s: str) -> str:
        for real_name, ph in names.items():
            s = s.replace(real_name, ph)
        s = re.sub(PREFIX + r"[0-9a-f]{10}-", PREFIX + "<run>-", s)
        # the endpoint host of a queue URL belongs to the target (AWS, an emulator's port), not to the behaviour
        s = UUID.sub("<uuid>", s)
        s = re.sub(r"/stream/\d{4}-\d\d-\d\dT[\d:.]+", "/stream/<label>", s)
        return QUEUE_HOST.sub("<endpoint>/", ACCOUNT.sub("<account>", s))

    def walk(v, key=None, parent=None):
        if isinstance(v, dict) and v.get("ServerSideEncryption") in ("aws:kms", "aws:kms:dsse"):
            # an SSE-KMS object's ETag is not the MD5 of its bytes: nothing to compare
            v = {**v, **({"ETag": "<kms-etag>"} if "ETag" in v else {})}
            for nested in ("CopyObjectResult", "CopyPartResult"):
                if isinstance(v.get(nested), dict) and "ETag" in v[nested]:
                    v[nested] = {**v[nested], "ETag": "<kms-etag>"}
        if isinstance(v, dict):
            if key == "Payload" and "$text" in v:       # a Lambda payload carries names and request ids: compare the text
                v = {k: x for k, x in v.items() if k != "$md5"}
            return {text(k): walk(x, k, key) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x, key, parent) for x in v]
        if isinstance(v, str):
            if key in SYMBOLS and v not in ("null", "") and not (key == "NextMarker" and record.get("service") == "s3"):
                seen.setdefault(((key.replace("Next", "").replace("Marker", "").replace("Source", "")
                                  .replace("Copy", "").replace("Continuation", "C").replace("DeleteMarker", "")) or "Marker", v),
                                len(seen) + 1)
                k2 = key.replace("Next", "").replace("Marker", "").replace("Source", "").replace("Copy", "") \
                    .replace("Continuation", "C").replace("DeleteMarker", "")
                k2 = k2 or "Marker"
                return f"<{k2}#{seen[(k2, v)]}>"
            if key in OWNER and parent in ("Owner", "Initiator", "Grantee"):
                return "<owner>"
            if key in ("SenderId",):
                return "<sender>"
            if key == "LastModified" and re.match(r"\d{4}-\d\d-\d\dT", v):
                return "<date>"
            if key == "RuntimeVersionArn" or (key == "Location" and any(s in v for s in ("X-Amz-", "awslambda", "simulated.invalid"))):
                return "<" + key + ">"          # a Lambda code URL is presigned; an S3 bucket Location is compared
            if key in ("CreationTime", "LastModifiedTime", "CreatedDate") and re.match(r"\d{4}-\d\d-\d\dT", v):
                return "<date>"
            if key == "FunctionUrl":
                return re.sub(r"https://[a-z0-9]{20,}\.lambda-url\.", "https://<url-id>.lambda-url.", v)
            if key == "Expiration" and "expiry-date=" in v:      # depends on the day of the run
                return re.sub(r'expiry-date="[^"]*"', 'expiry-date="<date>"', text(v))
            if key == "LogResult":
                return "<log>"
            if key in TIMES and v.isdigit():
                return "<time>"
            if key == "ApproximateReceiveCount" or key == "QueueArn":
                return text(v)
            return text(v)
        if key == "StartedTimestamp" and isinstance(v, int):
            return "<time>"
        return v

    steps = []
    for s in record["steps"]:
        s = dict(s)
        if "response" in s:
            s["response"] = walk(s["response"])
        if "error" in s:
            s["error"] = {"Code": s["error"].get("Code"), "Message": text(s["error"].get("Message") or "")}
        steps.append(s)
    return {"name": record["name"], "service": record["service"], "steps": steps}


# ------------------------------------------------------------------------------------------------- scoring
def _keys(v, prefix="") -> set:
    if isinstance(v, dict):
        out = set()
        for k, x in v.items():
            out.add(prefix + k)
            out |= _keys(x, prefix + k + ".")
        return out
    if isinstance(v, list):
        out = set()
        for x in v:
            out |= _keys(x, prefix + "[].")
        return out
    return set()


QUEUE_HOST = re.compile(r"https?://[^/\s\"]+/(?=<account>/)")
UNORDERED = ("TagSet", "Deleted", "Errors", "QueueUrls", "queueUrls", "GlobalSecondaryIndexes",
             "LocalSecondaryIndexes")      # lists whose order real S3 does not keep


def canon(record: dict) -> dict:
    """Lists real services return in no fixed order are sorted, and the opaque-id numbers (<VersionId#3>) are counted
    again in the order they then appear, so two recordings can be compared whatever order each service used."""
    sym = re.compile(r"<([A-Za-z]+)#\d+>")
    text = lambda v: sym.sub(lambda m: f"<{m.group(1)}>", json.dumps(v, sort_keys=True, ensure_ascii=False))

    def order(v, key=None):
        if isinstance(v, dict):
            return {k: order(x, k) for k, x in v.items()}
        if isinstance(v, list):
            v = [order(x, key) for x in v]
            return sorted(v, key=text) if key in UNORDERED else v
        return v

    seen: dict = {}

    def renumber(m):
        kind = seen.setdefault(m.group(1), {})          # each kind of id is counted on its own
        return f"<{m.group(1)}#{kind.setdefault(m.group(0), len(kind) + 1)}>"

    def number(v):
        if isinstance(v, dict):
            return {k: number(v[k]) for k in sorted(v)}
        if isinstance(v, list):
            return [number(x) for x in v]
        if isinstance(v, str):
            return sym.sub(renumber, v)
        return v

    steps = []
    for s in record["steps"]:
        s = dict(s)
        if "response" in s:
            s["response"] = number(order(s["response"]))
        steps.append(s)
    return {**record, "steps": steps}


def compare(real: dict, other: dict) -> dict:
    """Per step: outcome (ok, or the same error code and HTTP status), keys (same response keys), values (equal after
    masking), message (same error message). A scenario agrees when every step agrees on outcome, keys and values."""
    rows = []
    real, other = canon(real), canon(other)
    for a, b in zip(real["steps"], other["steps"]):
        if "wait" in a:
            continue
        outcome = a["ok"] == b.get("ok") and (a["ok"] or (a["error"]["Code"] == b.get("error", {}).get("Code")
                                                        and a.get("status") == b.get("status")))
        keys = outcome and (not a["ok"] or _keys(a["response"]) == _keys(b.get("response", {})))
        values = keys and (not a["ok"] or a["response"] == b.get("response"))
        message = outcome and (a["ok"] or a["error"]["Message"] == b.get("error", {}).get("Message"))
        rows.append({"op": a["op"], "outcome": bool(outcome), "keys": bool(keys), "values": bool(values),
                     "message": bool(message)})
    if len(real["steps"]) != len(other["steps"]):
        rows.append({"op": "<length>", "outcome": False, "keys": False, "values": False, "message": False})
    return {"name": real["name"], "steps": rows, "agrees": all(r["values"] for r in rows)}


def load(path: Path) -> list:
    data = json.loads(Path(path).read_text())
    return data if isinstance(data, list) else [data]
