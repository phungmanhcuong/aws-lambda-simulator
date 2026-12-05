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

## What "checked against real Lambda" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of Lambda. If you find a difference, the most useful report is a scenario file that shows it.
