"""Event source mappings: SQS queues and DynamoDB streams that invoke a function when a test calls `sim.poll()`.

The event documents and the failure rules follow the AWS Lambda developer guide."""
from __future__ import annotations

import base64
import copy
import json
import uuid

from .common import ACCOUNT, MISSING, LambdaError, NotSimulated, constraint, invalid, not_found
from .patterns import BadPattern, check_pattern, matches

SETTINGS = ("BatchSize", "MaximumBatchingWindowInSeconds", "FunctionResponseTypes", "FilterCriteria", "MaximumRetryAttempts")
STREAMS_ONLY = ("StartingPosition", "MaximumRetryAttempts")
QUEUE_GONE = ("Error occurred while ReceiveMessage. SQS Error Code: AWS.SimpleQueueService.NonExistentQueue. SQS Error "
              "Message: The specified queue does not exist.")


def client_for(target, service: str, region: str):
    """A boto3 client for a target: the client itself, or one with dummy credentials when the target is a simulator (it
    answers every client of its service while it is started)."""
    import boto3
    if hasattr(target, "meta") and getattr(target.meta, "service_model", None) is not None \
            and target.meta.service_model.service_name == service and target.meta.region_name == region:
        return target
    return boto3.session.Session().client(service, region_name=region, aws_access_key_id="testing",
                                          aws_secret_access_key="testing")


def _text(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def sqs_record(message: dict, arn: str) -> dict:
    """A received message as the record a function gets."""
    attributes = {name: {**({"stringValue": a["StringValue"]} if "StringValue" in a else {}),
                         **({"binaryValue": _text(a["BinaryValue"])} if "BinaryValue" in a else {}),
                         "stringListValues": [], "binaryListValues": [], "dataType": a["DataType"]}
                  for name, a in (message.get("MessageAttributes") or {}).items()}
    record = {"messageId": message["MessageId"], "receiptHandle": message["ReceiptHandle"], "body": message["Body"],
              "attributes": dict(message.get("Attributes") or {}), "messageAttributes": attributes}
    if message.get("MD5OfMessageAttributes"):
        record["md5OfMessageAttributes"] = message["MD5OfMessageAttributes"]
    return {**record, "md5OfBody": message["MD5OfBody"], "eventSource": "aws:sqs", "eventSourceARN": arn,
            "awsRegion": arn.split(":")[3]}


def stream_record(record: dict, arn: str) -> dict:
    """A record of GetRecords as the record a function gets: numbers for dates, base64 for binary values."""
    def plain(value):
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [plain(v) for v in value]
        if isinstance(value, (bytes, bytearray)):
            return _text(bytes(value))
        return value.timestamp() if hasattr(value, "timestamp") else value
    out = plain(record)
    if "userIdentity" in out:
        out["userIdentity"] = {k[0].lower() + k[1:]: v for k, v in out["userIdentity"].items()}
    return {**out, "eventSourceARN": arn}


def failed_ids(result: dict, known: list, reports: bool) -> list:
    """The records of a batch that failed: all of them after an error; with ReportBatchItemFailures the ones the function
    names. An answer that names an unknown record, or none properly, counts as a failure of the whole batch."""
    if result["error"]:
        return list(known)
    if not reports:
        return []
    try:
        answer = json.loads(result["payload"] or b"null")
    except ValueError:
        return list(known)
    if not answer or not isinstance(answer, dict) or answer.get("batchItemFailures") is None:
        return [] if answer is None or isinstance(answer, dict) else list(known)
    named = [f.get("itemIdentifier") if isinstance(f, dict) else None for f in answer["batchItemFailures"]]
    return list(known) if any(n not in known for n in named) else [k for k in known if k in named]


class Sources:
    # ------------------------------------------------------------------------------- the mappings
    def op_CreateEventSourceMapping(self, p):
        arn = p.get("EventSourceArn", "")
        self._check_batch_size(p)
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
        if kind not in ("sqs", "dynamodb"):
            raise NotSimulated("event source mappings other than SQS queues and DynamoDB streams are not simulated")
        if any(m["EventSourceArn"] == arn and m["FunctionArn"] == self._arn(fn.name, q) for m in self.mappings.values()):
            old = next(m for m in self.mappings.values() if m["EventSourceArn"] == arn and m["FunctionArn"] == self._arn(fn.name, q))
            raise LambdaError("ResourceConflictException", f"An event source mapping with {kind.upper() if kind == 'sqs' else kind}"
                              f" arn (\" {arn} \") and function (\" {fn.name} \") already exists. Please update or delete the "
                              f"existing mapping with UUID {old['UUID']}", 409)
        given = {k: copy.deepcopy(p[k]) for k in SETTINGS if p.get(k) is not None}
        self._check_mapping(kind, arn, fn, q, given)
        uuid_ = str(uuid.uuid4())
        mapping = {"UUID": uuid_, "BatchSize": 10 if kind == "sqs" else 100, "MaximumBatchingWindowInSeconds": 0,
                   "EventSourceArn": arn, "FunctionArn": self._arn(fn.name, q), "LastModified": self._moment(),
                   "State": "Creating", "StateTransitionReason": "USER_INITIATED" if kind == "sqs" else "User action",
                   "FunctionResponseTypes": [], **given,
                   "EventSourceMappingArn": f"arn:aws:lambda:{self.region}:{ACCOUNT}:event-source-mapping:{uuid_}"}
        if kind == "dynamodb":
            mapping.update(StartingPosition=p["StartingPosition"], LastProcessingResult="No records processed")
            mapping.setdefault("MaximumRetryAttempts", -1)
            self.positions[uuid_] = self._stream_start(arn, p["StartingPosition"])
        self.enabled[uuid_] = p.get("Enabled") is not False
        self.mappings[uuid_] = mapping
        return {**copy.deepcopy(mapping), "_status": 202}

    @staticmethod
    def _check_batch_size(p: dict):
        if p.get("BatchSize") is not None and p["BatchSize"] > 10000:
            raise constraint(p["BatchSize"], "batchSize", "Member must have value less than or equal to 10000")

    def _check_mapping(self, kind: str, arn: str, fn, q, settings: dict):
        """What the settings of a new or changed mapping may be, together with its queue or stream."""
        size, window = settings.get("BatchSize", 10), settings.get("MaximumBatchingWindowInSeconds", 0)
        if kind == "sqs" and settings.get("MaximumRetryAttempts") is not None:
            raise invalid("Unsupported MaximumRetryAttempts parameter for given event source mapping type.")
        if kind == "sqs" and arn.endswith(".fifo") and (size > 10 or window):
            raise invalid("A FIFO queue takes a batch size up to 10 and no batching window.")
        if kind == "sqs" and size > 10 and not window:
            raise invalid("Maximum batch window in seconds must be greater than 0 if maximum batch size is greater than 10")
        types = settings.get("FunctionResponseTypes") or []
        if any(t != "ReportBatchItemFailures" for t in types):
            raise constraint("[" + ", ".join(types) + "]", "functionResponseTypes", "Member must satisfy constraint: [Member "
                             "must satisfy enum value set: [ReportBatchItemFailures], Member must not be null]")
        filters = (settings.get("FilterCriteria") or {}).get("Filters") or []
        if len(filters) > 5:
            raise invalid("A maximum of 5 filters can be configured per event source mapping.")
        for f in filters:
            try:
                check_pattern(f.get("Pattern"))
            except BadPattern as e:
                raise invalid(f"Invalid filter pattern definition. {e}") from None
        if kind == "sqs" and self.sqs is not None:
            self._check_queue(arn, self._config(fn, q)[0]["Timeout"])

    def _check_queue(self, arn: str, timeout: int):
        """Lambda reads from the queue once: it must exist and hide a message for as long as the function may run."""
        from botocore.exceptions import ClientError
        sqs = client_for(self.sqs, "sqs", arn.split(":")[3])
        try:
            url = sqs.get_queue_url(QueueName=arn.split(":")[5])["QueueUrl"]
        except ClientError:
            raise invalid(QUEUE_GONE) from None
        visible = int(sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["VisibilityTimeout"])["Attributes"]["VisibilityTimeout"])
        if visible < timeout:
            raise invalid(f"Queue visibility timeout: {visible} seconds is less than Function timeout: {timeout} seconds")

    def _mapping(self, uuid_: str) -> dict:
        if uuid_ not in self.mappings:
            raise not_found(MISSING)
        m = self.mappings[uuid_]
        m["State"] = "Enabled" if self.enabled[uuid_] else "Disabled"
        return m

    def op_GetEventSourceMapping(self, p):
        return copy.deepcopy(self._mapping(p["UUID"]))

    def op_UpdateEventSourceMapping(self, p):
        self._check_batch_size(p)
        m = self._mapping(p["UUID"])
        fn, q = self._find(p if p.get("FunctionName") else {"FunctionName": m["FunctionArn"]})
        given = {k: copy.deepcopy(p[k]) for k in SETTINGS if p.get(k) is not None}
        kind = m["EventSourceArn"].split(":")[2]
        self._check_mapping(kind, m["EventSourceArn"], fn, q, {**{k: m[k] for k in SETTINGS if k in m}, **given})
        if "FilterCriteria" in given and not given["FilterCriteria"].get("Filters"):
            m.pop("FilterCriteria", None)                    # an empty FilterCriteria removes the filters
            del given["FilterCriteria"]
        state = "Updating"
        if p.get("Enabled") is not None and p["Enabled"] != self.enabled[p["UUID"]]:
            self.enabled[p["UUID"]] = p["Enabled"]
            state = "Enabling" if p["Enabled"] else "Disabling"
        m.update(given, FunctionArn=self._arn(fn.name, q), LastModified=self._moment())
        return {**copy.deepcopy(m), "State": state, "_status": 202}

    def op_DeleteEventSourceMapping(self, p):
        m = self._mapping(p["UUID"])
        for kept in (self.mappings, self.enabled, self.positions):
            kept.pop(p["UUID"], None)
        return {**copy.deepcopy(m), "State": "Deleting", "_status": 202}

    def op_ListEventSourceMappings(self, p):
        rows = [copy.deepcopy(self._mapping(u)) for u, m in list(self.mappings.items())
                if (p.get("FunctionName") is None or m["FunctionArn"].split(":")[6] == self._split(p["FunctionName"])[0])
                and p.get("EventSourceArn") in (None, m["EventSourceArn"])]
        return self._paged(rows, p, "EventSourceMappings")

    # ------------------------------------------------------------------------------- delivery
    def poll(self) -> list:
        """One pass over every enabled mapping: what is in its queue or stream now goes to its function."""
        self._settle()
        done = []
        for uuid_ in list(self.mappings):
            if uuid_ not in self.mappings or not self.enabled[uuid_]:       # a handler may change the mappings
                continue
            m = self._mapping(uuid_)
            self.region = m["FunctionArn"].split(":")[3]
            done += self._poll_queue(m) if m["EventSourceArn"].split(":")[2] == "sqs" else self._poll_stream(m)
        return done

    def _target_of(self, target, service: str):
        if target is None:
            raise NotSimulated(f"poll() needs the {service} simulator: Simulator({service}=...)")
        return target

    @staticmethod
    def _wanted(m: dict, record: dict) -> bool:
        filters = (m.get("FilterCriteria") or {}).get("Filters") or []
        return not filters or any(matches(json.loads(f["Pattern"]), record) for f in filters)

    def _deliver(self, m: dict, records: list, ids: list) -> dict:
        """Invoke the function of a mapping with a batch; the result says which records failed."""
        fn, q = self._find({"FunctionName": m["FunctionArn"]})
        c, version = self._routed(fn, q)
        if fn.concurrency == 0:                  # throttled: the batch was not processed
            result = {"error": True, "payload": b"", "log": "", "request_id": "", "throttled": True}
        else:
            result = self._run(fn, c, version, json.dumps({"Records": records}).encode(), self._arn(fn.name, q))
        self.invocations.append({"FunctionName": fn.name, "Version": version, "InvocationType": "EventSourceMapping", **result})
        self._run_later()
        failed = failed_ids(result, ids, "ReportBatchItemFailures" in m["FunctionResponseTypes"])
        return {"UUID": m["UUID"], "EventSourceArn": m["EventSourceArn"], "FunctionName": fn.name, "Version": version,
                "Records": len(records), "Failed": failed}

    def _poll_queue(self, m: dict) -> list:
        """Batches until the messages that were there at the start are received. A processed message is deleted. A failed one
        stays in the queue, hidden for the queue's visibility timeout; its redrive policy ends the attempts."""
        arn = m["EventSourceArn"]
        sqs = client_for(self._target_of(self.sqs, "sqs"), "sqs", arn.split(":")[3])
        url = sqs.get_queue_url(QueueName=arn.split(":")[5])["QueueUrl"]
        left = int(sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages"])
                   ["Attributes"]["ApproximateNumberOfMessages"])
        done, batch = [], []

        def flush():
            if batch:
                out = self._deliver(m, [sqs_record(x, arn) for x in batch], [x["MessageId"] for x in batch])
                for x in batch:
                    if x["MessageId"] not in out["Failed"]:
                        sqs.delete_message(QueueUrl=url, ReceiptHandle=x["ReceiptHandle"])
                done.append(out)
                batch.clear()
        while left > 0:
            got = sqs.receive_message(QueueUrl=url, MaxNumberOfMessages=min(10, left, m["BatchSize"] - len(batch)), WaitTimeSeconds=0,
                                      MessageSystemAttributeNames=["All"], MessageAttributeNames=["All"]).get("Messages") or []
            left -= len(got)
            for x in got:
                if self._wanted(m, sqs_record(x, arn)):
                    batch.append(x)
                else:                                        # a message no filter matches is deleted, not kept
                    sqs.delete_message(QueueUrl=url, ReceiptHandle=x["ReceiptHandle"])
            if not got or len(batch) >= m["BatchSize"]:
                flush()
            if not got:
                break
        flush()
        return done

    def _shards(self, streams, arn: str) -> list:
        return [s["ShardId"] for s in streams.describe_stream(StreamArn=arn)["StreamDescription"]["Shards"]]

    def _records_after(self, streams, arn: str, shard: str, number, limit: int) -> list:
        """Up to `limit` records of a shard after a sequence number (None: from its start)."""
        where = {"ShardIteratorType": "TRIM_HORIZON"} if number is None else \
            {"ShardIteratorType": "AFTER_SEQUENCE_NUMBER", "SequenceNumber": number}
        at = streams.get_shard_iterator(StreamArn=arn, ShardId=shard, **where)["ShardIterator"]
        return streams.get_records(ShardIterator=at, Limit=min(limit, 1000))["Records"]

    def _stream_start(self, arn: str, position: str) -> dict:
        """{shard: (last sequence number read, failed attempts)} of a new mapping."""
        from botocore.exceptions import ClientError
        if position not in ("TRIM_HORIZON", "LATEST"):
            raise invalid(f"Unsupported starting position {position} for a DynamoDB stream.")
        streams = client_for(self._target_of(self.dynamodb, "dynamodb"), "dynamodbstreams", arn.split(":")[3])
        try:
            shards = self._shards(streams, arn)
        except ClientError:
            raise invalid(f"Stream not found: {arn}") from None
        start = {}
        for shard in shards:
            number = None
            while position == "LATEST":
                rows = self._records_after(streams, arn, shard, number, 1000)
                if not rows:
                    break
                number = rows[-1]["dynamodb"]["SequenceNumber"]
            start[shard] = (number, 0)
        return start

    def _poll_stream(self, m: dict) -> list:
        """Batches in the order of each shard. A failed batch is tried again on the next poll, and holds back what follows,
        until it succeeds or MaximumRetryAttempts is used up."""
        arn, done, places = m["EventSourceArn"], [], self.positions[m["UUID"]]
        streams = client_for(self._target_of(self.dynamodb, "dynamodb"), "dynamodbstreams", arn.split(":")[3])
        for shard in self._shards(streams, arn):
            number, attempts = places.get(shard, (None, 0))
            ends = self._records_after(streams, arn, shard, number, 1000)     # what is there now; later writes wait for the next poll
            last = ends[-1]["dynamodb"]["SequenceNumber"] if ends else None
            while last is not None and (number is None or int(number) < int(last)):
                rows = self._records_after(streams, arn, shard, number, m["BatchSize"])
                records = [r for r in (stream_record(x, arn) for x in rows) if self._wanted(m, r)]
                end = rows[-1]["dynamodb"]["SequenceNumber"]
                if records:
                    ids = [r["dynamodb"]["SequenceNumber"] for r in records]
                    out = self._deliver(m, records, ids)
                    done.append(out)
                    m["LastProcessingResult"] = "PROBLEM: Function call failed" if out["Failed"] else "OK"
                    if out["Failed"]:
                        first = ids.index(out["Failed"][0])         # the records before the first failure are done
                        if first:
                            number, attempts = ids[first - 1], 0
                        attempts += 1
                        limit = m["MaximumRetryAttempts"]
                        if limit < 0 or attempts <= limit:
                            places[shard] = (number, attempts)
                            break
                number, attempts = end, 0
                places[shard] = (number, attempts)
        return done
