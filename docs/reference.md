# Reference

## `Simulator`

```python
Simulator(python=None, version="3.12", seed=None, role_can_invoke=False,
          sqs=None, dynamodb=None, handler_services=())
```

| Member | Meaning |
|---|---|
| `python` | The interpreter that runs handlers. Default: the one running the simulator (`sys.executable`) |
| `version` | The Python runtime of a function that names none: 3.11, 3.12, 3.13 or 3.14 |
| `seed` | Repeat the same choices when an alias with weights picks a version |
| `sqs`, `dynamodb` | Where `poll()` finds queues and streams: a started aws-sqs-simulator or aws-dynamodb-simulator `Simulator`, or a boto3 client |
| `poll()` | Deliver what waits in the sources of the enabled event source mappings, one pass over each. Returns one entry per batch: `UUID`, `EventSourceArn`, `FunctionName`, `Version`, `Records` (a count), `Failed` (ids) |
| `handler_services` | The boto3 services whose calls inside a handler go to the simulators of the test, e.g. `["s3", "dynamodb"]` |
| `start()` / `stop()` | Begin and end serving Lambda calls; also `with Simulator():`. `stop()` removes the unpacked code |
| `calls` | The calls served so far: `[(operation name, parameters), ...]` |
| `engine` | The state (`engine.functions`, `engine.invocations`, `engine.delivered`, `engine.layers`), for assertions in tests |
| `add_destination(arn, callback=None)` | Make an ARN (an SQS queue, an SNS topic, an event bus) valid as a destination of asynchronous invocations; `callback(record)` receives each invocation record |
| `Simulator(role_can_invoke=True)` | The execution role may invoke other functions: a function is accepted as an `OnSuccess` or `OnFailure` destination. By default it is refused with Lambda's message for a role without that permission |

Only the `lambda` service is served. Other services' clients are not touched.

`reset()` drops every function, layer, mapping and recorded call (keeping the runtime version and options).
pytest fixtures (`pytest11` entry point): `lambda_simulator` (a started `Simulator`; dummy AWS credentials and region
us-east-1 in the environment for the test) and `lambda_client`.

## Operations

| Area | Operations |
|---|---|
| Functions | `CreateFunction`, `GetFunction`, `GetFunctionConfiguration`, `UpdateFunctionCode`, `UpdateFunctionConfiguration`, `DeleteFunction`, `ListFunctions` |
| Versions | `PublishVersion`, `ListVersionsByFunction` |
| Aliases | `CreateAlias`, `GetAlias`, `UpdateAlias`, `DeleteAlias`, `ListAliases` |
| Invoke | `Invoke` (every invocation type, a qualifier, the log tail, the client context) |
| Asynchronous invocation | `PutFunctionEventInvokeConfig`, `UpdateFunctionEventInvokeConfig`, `GetFunctionEventInvokeConfig`, `DeleteFunctionEventInvokeConfig`, `ListFunctionEventInvokeConfigs` |
| Function URLs | `CreateFunctionUrlConfig`, `GetFunctionUrlConfig`, `UpdateFunctionUrlConfig`, `DeleteFunctionUrlConfig`, `ListFunctionUrlConfigs` (the configuration; no HTTP endpoint is served) |
| Permissions | `AddPermission`, `RemovePermission`, `GetPolicy` (the policy document is built and returned; nothing is enforced) |
| Layers | `PublishLayerVersion`, `GetLayerVersion`, `ListLayerVersions`, `DeleteLayerVersion`; the Layers of a function put each layer's python directory on the import path |
| Streaming | `InvokeWithResponseStream` (a Python function's response comes as one payload chunk and a completion event, as on real Lambda) |
| Event source mappings | `CreateEventSourceMapping`, `UpdateEventSourceMapping`, `GetEventSourceMapping`, `DeleteEventSourceMapping`, `ListEventSourceMappings` for SQS queues and DynamoDB streams, with filters, partial batch failures, and a retry limit for streams; `sim.poll()` delivers |
| Provisioned concurrency | `PutProvisionedConcurrencyConfig`, `GetProvisionedConcurrencyConfig`, `DeleteProvisionedConcurrencyConfig`, `ListProvisionedConcurrencyConfigs` (stored; ready at the next call) |
| Concurrency | `PutFunctionConcurrency`, `GetFunctionConcurrency`, `DeleteFunctionConcurrency` |
| Tags | `TagResource`, `UntagResource`, `ListTags` |
| Layer versions by ARN, layer permissions | `GetLayerVersionByArn`, `ListLayers`, `AddLayerVersionPermission`, `RemoveLayerVersionPermission`, `GetLayerVersionPolicy` |
| Recursion, runtime updates | `GetFunctionRecursionConfig`, `PutFunctionRecursionConfig`, `GetRuntimeManagementConfig`, `PutRuntimeManagementConfig` (stored and returned; nothing is enforced) |

Any other operation raises `NotSimulated`.

## Behaviour covered

| Behaviour | Notes |
|---|---|
| Function names | name, `name:qualifier`, full and partial ARNs, `Qualifier`; the not-found message of each call |
| Configuration | the fields and defaults real Lambda returns; `State` / `LastUpdateStatus` in progress in the answer to a change, finished at the next call; `RevisionId` changes as on real Lambda |
| Validation | retired runtimes, handler pattern, memory bound, reserved environment variables, a zip that cannot be read, a role of another account, `RevisionId` and `CodeSha256` conditions |
| Versions | numbering, publishing with nothing changed returns the last version, deleting a version an alias uses |
| Aliases | name rule, invoking through an alias; with a routing configuration, a share of the invocations runs the other version |
| Invoke results | JSON of the returned value; bytes returned as they are; `FunctionError: Unhandled` with `errorMessage`, `errorType`, `requestId`, `stackTrace` in the runtime's format with `/var/task/` paths |
| Start-up errors | `Runtime.HandlerNotFound`, `Runtime.ImportModuleError`, `Runtime.MalformedHandlerName`, `Runtime.UserCodeSyntaxError`, `Runtime.MarshalError` |
| Timeouts | `Sandbox.Timedout` with Lambda's message after the function's `Timeout` |
| Reserved concurrency 0 | `TooManyRequestsException` on a synchronous Invoke; an `Event` invocation is accepted (202) and not run |
| Order of checks on Invoke | as on real Lambda: payload size (6 MB, 1 MB for `Event`), then the payload's JSON with the service's own messages, then the client context, then the function |
| Asynchronous invocations | an error is retried twice, or `MaximumRetryAttempts` times; then the invocation record goes to the `OnFailure` destination, a success to `OnSuccess`. Attempts follow at once (real Lambda waits one and two minutes) |
| Execution environments | one per version and configuration: module state and `/tmp` stay between invocations; a code or configuration change starts a new one; a timeout or an exit restarts the module and keeps `/tmp`. `/tmp` is a directory of the environment, so tests do not share files |
| What a handler sees | the context attributes and the environment variable names of the python3.12 runtime, `TZ` and `LANG` as there; the paths are local ones |

## Function code and runtimes

Function code may come from `ZipFile` or from S3 (`S3Bucket`, `S3Key`, `S3ObjectVersion`): it is read through a boto3
S3 client, `sim.engine.s3` if set, else `boto3.client("s3")` at call time (which aws-s3-simulator answers when it
runs). A missing bucket or key is Lambda's `InvalidParameterValueException` naming the S3 error, as recorded.
Runtimes python3.8 to python3.15 are accepted (python3.14 and 3.15 recorded on real Lambda 2026-12-07).


## Errors

Errors are raised by botocore as `ClientError` or the modeled subclass (`ResourceNotFoundException`,
`ResourceConflictException`, `InvalidParameterValueException`, `PreconditionFailedException`,
`TooManyRequestsException`), with the code, the HTTP status and, for the recorded cases, the message of real Lambda.
