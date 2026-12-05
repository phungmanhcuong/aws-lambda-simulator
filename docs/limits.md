# Limits

## Not simulated

Any operation outside the [reference](reference.md) raises `NotSimulated`: event source mappings, function URLs,
layers, permissions and resource policies, provisioned concurrency, event invoke configuration, code signing,
`InvokeWithResponseStream`, `InvokeAsync`.

Options that raise `NotSimulated`: runtimes other than Python, container images, code from S3, layers, VPC
configuration.

## Simulated with a difference

| Topic | Difference |
|---|---|
| The interpreter | Handlers run in your Python, not in the Lambda runtime of `Runtime`: the Python version, the installed packages (boto3 included) and the operating system are yours |
| Isolation | A child process with the function's environment variables, not a sandbox: the handler can read your files and reach the network. AWS credentials in the environment are removed |
| Execution environments | Every invocation is a new process: module-level state and `/tmp` content are not kept between invocations, there is no warm start |
| Paths | The code is unpacked into a temporary directory, which is the working directory, the first `sys.path` entry and `LAMBDA_TASK_ROOT`. Real Lambda uses `/var/task`; stack traces show `/var/task` as there, but a handler that returns its own paths returns other values |
| Stack traces of the runtime itself | copied from the python3.12 runtime (importlib frames, the `bootstrap.py` frame), whatever Python runs the handler |
| Memory | `MemorySize` is reported to the handler and not enforced |
| Timeout | Enforced by stopping the process; the time needed to start Python counts |
| A boto3 call inside the handler | goes to AWS (or fails without credentials): the simulators of this family patch only the process they run in |
| `InvocationType="Event"` | runs at once and once: no queue, no retries, no destinations |
| State | A function or version is `Active` at the next call |
| IAM | The role is not checked, except that a role of another account is refused |
| Log tail | The handler's output between `START` and `REPORT` lines with invented durations |
| Invalid JSON payload | The error code is real Lambda's; the parser detail in the message is Python's |
| Alias routing | `RoutingConfig` is stored and returned; invocations always go to `FunctionVersion` |
| Messages | Error codes follow the recordings; messages are exact for the recorded cases and may differ in wording elsewhere |

## Differences the held-out scenarios found

The held-out file was scored once and the engine was not changed afterwards, so these remain (13 of 40 scenarios):

| Topic | Real Lambda | The simulator |
|---|---|---|
| Order of checks on `Invoke` | the payload is checked first: invalid JSON is `InvalidRequestContentException` also for a missing function or one with reserved concurrency 0 | the function and its concurrency are checked first |
| Payloads that are JSON only loosely (some non-standard literals) | refused | passed to the handler |
| `InvocationType="Event"` with reserved concurrency 0 | accepted (202): the event is queued | `TooManyRequestsException` |
| `PublishVersion` with both a wrong `RevisionId` and a wrong `CodeSha256` | `PreconditionFailedException` | the code hash is reported |
| Alias and tag validation | an alias name is validated before the function is looked up; some tag keys are refused; `DeleteAlias` validates the name | the lookup comes first; those keys and names are accepted |
| `CreateFunction` right after deleting a function of that name, version numbers after re-creation | as recorded in [the findings](real-lambda-findings.md): numbers can continue | start again at 1 |
| `UpdateFunctionCode` with `DryRun` | `State` can read `Pending` / "being restored" | `Active` |

moto was run without Docker, so it could not execute handlers; its numbers in the [comparison](comparison.md) are
for its management API and for how it answers `Invoke` without a container runtime. LocalStack is not in the
comparison: the version that starts without a licence could not start functions on the test host.

## What "checked against real Lambda" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of Lambda. If you find a difference, the most useful report is a scenario file that shows it.
