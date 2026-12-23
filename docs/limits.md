# Limits

## Not simulated

Any operation outside the [reference](reference.md) raises `NotSimulated`: code signing configurations, `InvokeAsync`,
durable functions, capacity providers and the account settings calls.

So does an option with an effect the simulator does not have:

- container images, and runtimes other than Python;
- of a function: `VpcConfig`, `FileSystemConfigs`, `DeadLetterConfig`, `KMSKeyArn`, `CodeSigningConfigArn`, `ImageConfig`,
  `RuntimeConfig`, `CapacityProviderConfig`, `DurableConfig`, `TenancyConfig`, `AcceleratorConfig`, `PublishTo`, and `SnapStart`
  for published versions. An empty value (no subnets, no target) is accepted;
- of `UpdateFunctionCode`: `SourceKMSKeyArn` and `S3ObjectStorageMode`; layer content from S3;
- of `Invoke`: `TenantId` and `DurableExecutionName`;
- of `AddPermission`: `EventSourceToken` and `InvokedViaFunctionUrl`; `MasterRegion` of `ListFunctions`;
- event source mappings for anything but SQS queues and DynamoDB streams (Kinesis, Kafka, MQ, DocumentDB); and of the others
  the settings `ScalingConfig`, `ParallelizationFactor`, `DestinationConfig`, `BisectBatchOnFunctionError`,
  `MaximumRecordAgeInSeconds`, `TumblingWindowInSeconds`, `MetricsConfig`, `ProvisionedPollerConfig`, `KMSKeyArn`, `Tags`.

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
| boto3 inside the handler | With `Simulator(handler_services=["s3", ...])` calls to those services are answered by the simulators running in the test, never by AWS. A service that is not named goes to AWS, with credentials that do not work |
| Handlers that invoke functions | Through `handler_services=["lambda"]`. An `Event` invocation made by a handler runs when the outermost handler has returned; more than 100 in a row raise `NotSimulated`, as does a function that invokes itself and waits |
| `InvocationType="Event"` | runs at once; retries and destinations follow the event invoke configuration, and a destination is delivered to the hook (`sim.add_destination`) or to another simulated function |
| State and timing | A function or version is `Active` at the next call. On real Lambda some changes take seconds: an alias that was just moved, or reserved concurrency that was just set to 0, can still act on the old value, and a version's `RevisionId` changes once when its internal work ends |
| IAM | The role is not checked, except that a role of another account is refused, and a function destination is refused as Lambda refuses it for a role with only the basic execution policy (every recording); `Simulator(role_can_invoke=True)` accepts it, for a role that may invoke the destination |
| Log tail | The handler's output between `START` and `REPORT` lines with invented durations |
| Invalid JSON payload | The error code is real Lambda's; the parser detail in the message is Python's |
| Alias routing | Each invocation of a weighted alias picks its version at random, as on Lambda; `Simulator(seed=...)` makes the choices repeatable |
| Concurrency | One call at a time: invocations from several threads run one after another, and reserved concurrency above 0 is not enforced. **Two threads can block each other for good** when functions and another simulator call each other in a circle: one thread publishes to a topic that invokes a function while the other runs a function that publishes to that topic (`handler_services`). Make such calls from one thread |
| Messages | Error codes follow the recordings; messages are exact for the recorded cases and may differ in wording elsewhere |
| Event source mappings | Nothing is delivered until the test calls `sim.poll()`: one pass over the messages and changes that are there. `MaximumBatchingWindowInSeconds` is stored; no poll waits for it |
| Recursion and runtime management configs | Stored and returned, without effect. On Lambda `PutRuntimeManagementConfig` starts an update: calls that change the function in the next seconds answer 409 (recorded); here they succeed |

## Not checked against AWS yet

0.5.0 and 0.6.0 were written without access to an AWS account. These answers follow neighbouring recordings or the Lambda
documentation; no recording shows them:

| Topic | What the simulator does |
|---|---|
| `LoggingConfig` with the JSON format and no levels | `ApplicationLogLevel` and `SystemLogLevel` are `INFO`, the documented default |
| The log tail of a function with the JSON log format | Text, as for the text format |
| `RoutingConfig` with a weight above 0 | That share of the invocations runs the other version. The recordings use the weight 0 only |
| An unknown `InvocationType`, `LogType`, `FunctionUrlAuthType`, `CompatibleArchitecture`, log format or level, tracing mode | `ValidationException` in the wording of other enums; the order of the allowed values may differ |
| A function name or layer name that is an ARN of something else | `ValidationException` with the pattern recorded for other bad function names |
| `ListFunctions` with `FunctionVersion="ALL"` | `$LATEST` and every version, as in `ListVersionsByFunction` |
| Event source mappings: the answer of a successful `CreateEventSourceMapping`, `UpdateEventSourceMapping`, the event documents, filters, what an answer with `batchItemFailures` means | As the Lambda developer guide describes them |
| The errors of a mapping: a missing queue or stream, a short visibility timeout, a batch size without a window, a second mapping | The error code from the API reference; the wording is not from a recording |
| A stale `RevisionId` on `RemovePermission` | As recorded for `AddPermission` |

## Where real Lambda gives no fixed answer

Most recordings that still differ from the simulator are of these kinds:

| Topic | Real Lambda | The simulator |
|---|---|---|
| A change that needs seconds: a moved alias, reserved concurrency set to 0, a new runtime | the old value or `InProgress` for a moment | at once |
| `/tmp` after `sys.exit` or `os._exit` | empty in some recordings, kept in others | kept |
| `sys.path` entries under `/opt` | listed once or twice (recorded both ways) | listed once, and only with a layer |
| Markers of a list, the order of versions after many publishes | opaque; not always by number | `sim-<n>`; by number |

These depend on the machine that runs the tests:

| What the handler uses | Real Lambda | Here |
|---|---|---|
| `locale.getlocale()` and `getdefaultlocale()` | `("en_US", "UTF-8")` | the host's answer (`None` on macOS) |
| `import simplejson` | the runtime ships it | importable only when it is installed locally |
| `spwd`, `os.timerfd_create` and other Linux-only parts of the standard library | present | absent on macOS |

## What files written after the code found

These numbers are what to expect on requests that nobody has recorded yet. Each file was written after the engine was
frozen and scored once on it. What it found was partly fixed later, so today's numbers say less.

| File | First run | Today |
|---|---|---|
| `holdout_a.json` (0.1.0) | 27 of 40 | 39 of 40 |
| `holdout_b.json` (0.2.0) | 34 of 47 | 41 of 47 |
| `p4_lam_h1.json` (0.3.0), on Python 3.11 / 3.12 / 3.13 | 32 / 31 / 33 of 39 | 37 / 36 / 37 of 39 |
| `holdout_r5.json` (0.4.0), on Python 3.11 / 3.12 / 3.13 | 11 / 13 / 13 of 22 | 15 / 17 / 17 of 22 |

moto was run without Docker, so it could not execute handlers; its numbers in the [comparison](comparison.md) are for
its management API and for how it answers `Invoke` without a container runtime. LocalStack is not in the comparison: the
version that starts without a licence could not start functions on the test host.

## What "checked against real Lambda" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of Lambda. If you find a difference, the most useful report is a scenario file that shows it.
