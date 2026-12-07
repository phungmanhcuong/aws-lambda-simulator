# Limits

## Not simulated

Any operation outside the [reference](reference.md) raises `NotSimulated`: code signing, `InvokeAsync`, function
recursion settings, SnapStart, and the account settings calls.

Options that raise `NotSimulated`: runtimes other than Python, container images, code from S3, VPC configuration,
file systems.

## Simulated with a difference

| Topic | Difference |
|---|---|
| The interpreter | Handlers run in your Python, not in the Lambda runtime of `Runtime`: the Python version, the installed packages (boto3 included) and the operating system are yours |
| Isolation | A child process with the function's environment variables, not a sandbox: the handler can read your files and reach the network. AWS credentials in the environment are removed |
| Execution environments | One process per function version, kept between invocations as a warm environment (module state and `/tmp` survive); a new one after a configuration or code change. Real Lambda may also start parallel environments and retire idle ones at times no test can predict |
| Paths | The code is unpacked into a temporary directory, which is the working directory, the first `sys.path` entry and `LAMBDA_TASK_ROOT`. Real Lambda uses `/var/task`; stack traces show `/var/task` as there, but a handler that returns its own paths returns other values |
| Stack traces of the runtime itself | copied from the python3.12 runtime (importlib frames, the `bootstrap.py` frame), whatever Python runs the handler |
| Memory | `MemorySize` is reported to the handler and not enforced |
| Timeout | Enforced by stopping the process; the time needed to start Python counts |
| A boto3 call inside the handler | goes to AWS (or fails without credentials): the simulators of this family patch only the process they run in |
| `InvocationType="Event"` | runs at once; retries and destinations follow the event invoke configuration, and a destination is delivered to the hook (`sim.add_destination`) or to another simulated function |
| State and timing | A function or version is `Active` at the next call. On real Lambda some changes take seconds: an alias that was just moved, or reserved concurrency that was just set to 0, can still act on the old value, and a version's `RevisionId` changes once when its internal work ends |
| IAM | The role is not checked, except that a role of another account is refused, and a function destination is refused as Lambda refuses it for a role with only the basic execution policy (every recording); `Simulator(role_can_invoke=True)` accepts it, for a role that may invoke the destination |
| Log tail | The handler's output between `START` and `REPORT` lines with invented durations |
| Invalid JSON payload | The error code is real Lambda's; the parser detail in the message is Python's |
| Alias routing | `RoutingConfig` is stored and returned; invocations always go to `FunctionVersion` |
| Messages | Error codes follow the recordings; messages are exact for the recorded cases and may differ in wording elsewhere |

| Event source mappings | Created, read, listed and deleted with their states; nothing is polled or delivered from a queue or stream |

## Differences the held-out scenarios of 0.3.0 found

The held-out file for 0.3.0 has 39 scenarios and 230 calls:
- Gemini wrote it after the engine was frozen at 86b1f2a;
- it was recorded on real Lambda with python3.11, python3.12 and python3.13;
- it was scored once on each runtime: 32, 31 and 33 scenarios agree, with 100% of the calls having the same outcome.

| What the scenario used | Real Lambda | Here |
|---|---|---|
| `locale.getlocale()` and `getdefaultlocale()` | `("en_US", "UTF-8")` | the host's answer (`None` on macOS) |
| `import simplejson` | the runtime ships it | importable only when it is installed locally |
| `spwd`, `os.timerfd_create` and other Linux-only parts of the standard library | present | absent on macOS |
| `sys.path` entries under `/opt` | listed once or twice depending on the scenario (recorded both ways) | listed once, and only with a layer |
| A returned `bytearray` | `Runtime.MarshalError` | sent as bytes (fixed after the frozen run) |
| `/tmp` after `sys.exit` or `os._exit` in some scenarios | empty | kept, as other recordings show |
| `LastUpdateStatus` right after changing the runtime | `InProgress` for a moment | `Successful` |

## Differences the held-out scenarios of 0.2.0 found

Each release is scored once on a held-out file written after the engine was frozen; its misses are listed here and
not fitted.

**0.2.0** (`holdout_b.json`, 47 scenarios from two Gemini answers; 13 differ). Most of them are one topic:

| Topic | Real Lambda | The simulator |
|---|---|---|
| A function destination in `PutFunctionEventInvokeConfig` (6 scenarios) | refused when the execution role may not call `InvokeFunction` on it, which was the case for the role the recordings used | accepted (no IAM) |
| `LoggingConfig` of `CreateFunction` with the JSON log format | `ApplicationLogLevel` and `SystemLogLevel` filled in | absent |
| `CreateFunctionUrlConfig` | `InvokeMode` in some answers | absent |
| Importing from a layer's `site-packages` in some layouts | `FunctionError` | the import works |
| `InvokeWithResponseStream` of a handler that returns nothing | one empty `PayloadChunk` | no chunk |
| `UpdateFunctionConfiguration` on a function whose creation failed, with reserved variables | `ResourceNotFoundException` | the variables are reported first |
| What a handler sees of `/tmp` on its first call, and the version list order after many publishes | as recorded | differs in one field each |

**0.1.0** (`holdout_a.json`, 40 scenarios). 0.1.0 agreed on 27; after the 0.2.0 fixes 38 agree. The two left are the
timing effects above.

moto was run without Docker, so it could not execute handlers; its numbers in the [comparison](comparison.md) are
for its management API and for how it answers `Invoke` without a container runtime. LocalStack is not in the
comparison: the version that starts without a licence could not start functions on the test host.

## What "checked against real Lambda" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of Lambda. If you find a difference, the most useful report is a scenario file that shows it.

## Found by the 0.4.0 held-out file and left as they are

`PutRuntimeManagementConfig` starts an update on Lambda: calls that change the function in the next seconds answer
409 (`ResourceConflictException`, "An update is in progress"); the simulator finishes every update at once, so
those calls succeed here (and a version published then exists here but not on Lambda).
