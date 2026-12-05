# What real AWS Lambda does

Behaviours found in the recordings (region ap-southeast-1, runtime python3.12, December 2026, boto3 1.44) that
differ from what is commonly assumed, or from what other emulators return.

## Invoke

| Handler or request | Real Lambda |
|---|---|
| returns `bytes` | the bytes are the payload as they are, with no `FunctionError` |
| returns a `set` | `FunctionError: Unhandled`, `Runtime.MarshalError`: "Unable to marshal response: Object of type set is not JSON serializable" |
| raises an exception | HTTP 200 with `FunctionError: Unhandled`; the payload holds `errorMessage`, `errorType`, `requestId` and `stackTrace` lines such as `  File "/var/task/handler.py", line 4, in handler\n    <source line>\n` |
| handler function missing, module missing, handler without a dot, syntax error | `Runtime.HandlerNotFound`, `Runtime.ImportModuleError`, `Runtime.MalformedHandlerName`, `Runtime.UserCodeSyntaxError`, each with `"requestId": ""` |
| runs longer than `Timeout` | HTTP 200, `{"errorType":"Sandbox.Timedout","errorMessage":"RequestId: ... Error: Task timed out after 1.00 seconds"}` (no spaces in this JSON) |
| no `Payload` | the event is `{}` |
| `InvocationType="DryRun"` / `"Event"` | status 204 / 202, an empty payload, no `ExecutedVersion` |
| reserved concurrency 0 | HTTP 429 `TooManyRequestsException`: "Rate Exceeded." |
| `context.memory_limit_in_mb` | a string |

## The Python runtime, continued

| Handler or request | Real Lambda |
|---|---|
| returns `float("nan")` or infinity | the payload is `NaN`, `Infinity`, `-Infinity`, also inside objects: not valid JSON, no error |
| returns a `Decimal` | a JSON number with the Decimal's digits (`0.10` stays `0.10`) |
| returns a named tuple | a JSON object with the field names; a plain tuple is an array |
| returns more than 6,291,556 bytes | `FunctionError: Unhandled`, `Function.ResponseSizeTooLarge`, in indented JSON |
| an exception message with non-ASCII text | not escaped in the payload |
| `sys.exit(0)` / `sys.exit(1)` / `KeyboardInterrupt` | `Runtime.ExitError`: "Runtime exited without providing a reason" / "... exit status 1" / "... signal: interrupt" |
| `RecursionError` | three frames of the repeated call, then `[Previous line repeated 991 more times]` |
| the module raises while it is imported | `"requestId": ""` and a stack trace that starts with seven importlib frames of the runtime |
| the handler is not callable or takes the wrong arguments | `TypeError` with one stack frame of the runtime's own `bootstrap.py` |
| the module sleeps 1.5 s at import and `Timeout` is 1 | the invocation succeeds: importing is not counted against `Timeout` |
| `context.identity` | an object whose `cognito_identity_id` and `cognito_identity_pool_id` are `None` |
| a payload of `NaN` | `InvalidRequestContentException` |
| `FunctionName="name:1"` with another `Qualifier` | `InvalidParameterValueException`: "The derived qualifier from the function name does not match the specified qualifier." |

## Functions and versions

| Request | Real Lambda |
|---|---|
| `CreateFunction` | HTTP 201 with `State: Pending`; `Timeout: 901` was accepted |
| `CreateFunction` with `Publish=True` | `Version: "1"` with the unqualified `FunctionArn` |
| `PublishVersion` with nothing changed | returns the last version again, same number |
| `RevisionId` | changes when a change is accepted and again when it has been applied |
| `ListVersionsByFunction` | `$LATEST` first with `FunctionArn` ending in `:$LATEST`; entries carry no `State` |
| `UpdateFunctionConfiguration` on `name:1` | `InvalidParameterValueException`: "This API only supports unqualified ARN or $LATEST." |
| `DeleteFunction` with `Qualifier="$LATEST"` | `InvalidParameterValueException`: "$LATEST version cannot be deleted without deleting the function." |
| `DeleteFunction` of a version an alias uses | HTTP 409: "Unable to delete version because the following aliases reference it: [live]" |
| not-found messages | `GetFunction`: "Function not found: arn:...:function:name"; `Invoke` adds `:$LATEST`; `GetAlias`: "Cannot find alias arn: ..."; `UpdateAlias`: "Alias not found: ..." |
| `DeleteAlias` of a missing alias | succeeds (204) |
| a role of another account | HTTP 403 `AccessDeniedException`: "Cross-account pass role is not allowed." |
