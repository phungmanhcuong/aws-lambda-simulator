# Reference

## `Simulator`

```python
Simulator(python=None)
```

| Member | Meaning |
|---|---|
| `python` | The interpreter that runs handlers. Default: the one running the simulator (`sys.executable`) |
| `start()` / `stop()` | Begin and end serving Lambda calls; also `with Simulator():`. `stop()` removes the unpacked code |
| `calls` | The calls served so far: `[(operation name, parameters), ...]` |
| `engine` | The state (`engine.functions`, `engine.invocations`), for assertions in tests |

Only the `lambda` service is served. Other services' clients are not touched.

## Operations

| Area | Operations |
|---|---|
| Functions | `CreateFunction`, `GetFunction`, `GetFunctionConfiguration`, `UpdateFunctionCode`, `UpdateFunctionConfiguration`, `DeleteFunction`, `ListFunctions` |
| Versions | `PublishVersion`, `ListVersionsByFunction` |
| Aliases | `CreateAlias`, `GetAlias`, `UpdateAlias`, `DeleteAlias`, `ListAliases` |
| Invoke | `Invoke` with `RequestResponse`, `Event` and `DryRun`, `Qualifier`, `LogType="Tail"` |
| Concurrency | `PutFunctionConcurrency`, `GetFunctionConcurrency`, `DeleteFunctionConcurrency` |
| Tags | `TagResource`, `UntagResource`, `ListTags` |

Any other operation raises `NotSimulated`.

## Behaviour covered

| Behaviour | Notes |
|---|---|
| Function names | name, `name:qualifier`, full and partial ARNs, `Qualifier`; the not-found message of each call |
| Configuration | the fields and defaults real Lambda returns; `State` / `LastUpdateStatus` in progress in the answer to a change, finished at the next call; `RevisionId` changes as on real Lambda |
| Validation | retired runtimes, handler pattern, memory bound, reserved environment variables, a zip that cannot be read, a role of another account, `RevisionId` and `CodeSha256` conditions |
| Versions | numbering, publishing with nothing changed returns the last version, deleting a version an alias uses |
| Aliases | name rule, routing configuration stored and returned, invoking through an alias |
| Invoke results | JSON of the returned value; bytes returned as they are; `FunctionError: Unhandled` with `errorMessage`, `errorType`, `requestId`, `stackTrace` in the runtime's format with `/var/task/` paths |
| Start-up errors | `Runtime.HandlerNotFound`, `Runtime.ImportModuleError`, `Runtime.MalformedHandlerName`, `Runtime.UserCodeSyntaxError`, `Runtime.MarshalError` |
| Timeouts | `Sandbox.Timedout` with Lambda's message after the function's `Timeout` |
| Reserved concurrency 0 | `TooManyRequestsException` on Invoke |

## Errors

Errors are raised by botocore as `ClientError` or the modeled subclass (`ResourceNotFoundException`,
`ResourceConflictException`, `InvalidParameterValueException`, `PreconditionFailedException`,
`TooManyRequestsException`), with the code, the HTTP status and, for the recorded cases, the message of real Lambda.
