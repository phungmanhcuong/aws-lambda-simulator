# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.6.1] - 2026-12-26

### Fixed
- boto3 calls inside a handler (`handler_services`) took about 0.1 s each, so that some 20 of them reached the default timeout
  of 3 seconds. An invocation makes one client per service now; 20 calls take 0.02 s instead of 2.9 s.

## [0.6.0] - 2026-12-23

### Added
- Queues and streams invoke functions: `Simulator(sqs=, dynamodb=)` and `sim.poll()`. Batches, filters,
  `ReportBatchItemFailures`, retries through the queue's visibility timeout and dead-letter queue; streams in order, with
  `MaximumRetryAttempts`. `UpdateEventSourceMapping`, mappings of DynamoDB streams, `Enabled=False`.
- boto3 inside a handler reaches the simulators of the test: `Simulator(handler_services=["s3", "dynamodb"])`. A named service
  without a running simulator raises `NotSimulated`; nothing is sent to AWS.
- [Recipe](docs/recipes.md#a-pipeline-upload-queue-function-table): an upload to S3 that becomes a DynamoDB item.
- Every test is a story (Given / When / Then), collected in [docs/stories.md](docs/stories.md).

### Changed
- `CreateEventSourceMapping` checks the queue when `sqs=` is given: it must exist, and hide messages at least as long as the
  function may run. The same mapping twice is refused, and so is a batch size above 10 without a batching window.

## [0.5.0] - 2026-12-23

### Added
- A weighted alias sends that share of its invocations to its other version. `Simulator(seed=...)` repeats the same
  choices. Before, every invocation went to `FunctionVersion`.
- `ListFunctions` reads `MaxItems`, `Marker` and `FunctionVersion="ALL"`; `ListEventSourceMappings` reads `EventSourceArn`.

### Changed
- An option without an effect here raises `NotSimulated` instead of being ignored: `DeadLetterConfig`, `KMSKeyArn`,
  `FileSystemConfigs`, `SnapStart`, filters of an event source mapping and others, listed in [limits](docs/limits.md).
- An unknown value of an option with a fixed list (`InvocationType`, `LogType`, log format and levels, ...) is a
  `ValidationException`; it was accepted.

### Fixed
- An ARN that does not name a function or layer is a `ValidationException`. It ended in a Python `IndexError`. Found by
  altering the recorded requests at random; 31,753 such requests find no Python error now.
- Calls from several threads are answered one at a time; two could read each other's result.
- `LoggingConfig` with the JSON format fills in its log levels; `UpdateFunctionCode` checks `Architectures`;
  `RemovePermission` checks `RevisionId`.
- [Limits](docs/limits.md) was out of date: function code from S3 and recursion configs are simulated since 0.4.0.

## [0.4.1] - 2026-12-07

### Fixed
- From the held-out file Gemini wrote for 0.4.0, recorded on python3.11, 3.12 and 3.13 and scored once on the
  frozen 0.4.0 (11, 13 and 13 of 22 scenarios agreed; now 15, 17 and 17): a stale `RevisionId` on
  `AddLayerVersionPermission` / `RemoveLayerVersionPermission` is 412 once a policy exists; a statement id outside
  `[a-zA-Z0-9-_]+` is refused; recursion configs refuse a qualified function name; runtime management configs check
  their qualifier and show it in `FunctionArn`, and refuse a `RuntimeVersionArn` that is not a runtime version. What
  is left is listed in [limits](docs/limits.md).

## [0.4.0] - 2026-12-07

### Added
- Recorded on real Lambda first (`features_0_3.json` on python3.11/3.12/3.13: first run 1 of 4, now 4 of 4):
  `GetLayerVersionByArn`, `ListLayers`, layer version permissions (`AddLayerVersionPermission`,
  `RemoveLayerVersionPermission`, `GetLayerVersionPolicy`), recursion and runtime management configs, function code
  from S3 (through any boto3 S3 client), runtimes python3.14 and python3.15 (3.14 runs on its own Python).
- `Simulator.reset()`; pytest fixtures `lambda_simulator` and `lambda_client`; `Simulator(version="3.14")`.
- Fixed after the Gemini review of the diff (checked in the code): `reset()` closes the warm worker processes;
  layer ARNs are checked field by field; an S3 error without a response document no longer crashes; a failed S3 code
  update leaves the function unchanged; `UpdateFunctionCode` without a source is `InvalidParameterValueException`.
- Layer paths on Linux: the folders are checked before the mounts are installed (CI was red since 04c6f8d).
- Docs: [recipes](docs/recipes.md), [migrating](docs/migrating.md), [FAQ](docs/faq.md); getting started runs as
  copied; the interpreter row says which Python runs a function.

## [0.3.0] - 2026-12-06

### Added
- Runtimes python3.11, python3.12 and python3.13, each recorded on real AWS Lambda ([runtimes](docs/versions.md)):
  `Simulator(version=...)` sets the default; each function runs on a local Python of its runtime when one is
  installed. Per runtime: frames of import-time errors, the standard library path, escaping of non-ASCII results and
  errors (3.11), `AWS_EXECUTION_ENV`, the libc of the runtime's OS.

### Fixed
- Found by the 0.3.0 rounds: a circular result is `Runtime.MarshalError`; a lone surrogate ends the runtime; layer
  frames shown under `/opt`; the context class's module; `Runtime` and `Handler` required on create; deprecated
  runtimes accepted in updates and layers; `ListLayerVersions` checks `CompatibleRuntime`; a `bytearray` result is a
  `MarshalError`.
- Found by CI on Linux: a frame under `/opt` is a layer's only when it is in the layer; an interpreter under `/opt`
  (where Lambda mounts layers) runs a runtime only when no other one of that version is installed.


### Changed
- A function as a destination of asynchronous invocations is refused by default, with Lambda's message for an
  execution role that may not invoke it, as in every recording; `Simulator(role_can_invoke=True)` accepts it.

### Fixed
- `/var/task` and `/opt` are read-only for the handler (a write is `OSError`, EROFS), as on Lambda; a missing
  function is reported before a reserved environment variable in `UpdateFunctionConfiguration`. A layer's
  `python/lib/python3.X/site-packages` (for the function's runtime) is on the import path before `python/`, as on Lambda. `ListFunctionEventInvokeConfigs` lists aliases first, then the others in the order they were last changed; log levels with `LogFormat` Text are refused, as on Lambda.

## [0.2.1] - 2026-12-05

### Fixed
- Found by the 0.2.0 held-out file, each recorded on real Lambda: `LoggingConfig` keeps the format and log levels
  given at creation; `CreateFunctionUrlConfig` names an invoke mode that was given; a handler error in
  `InvokeWithResponseStream` comes as a payload chunk followed by `InvokeComplete` with the error code.

## [0.2.0] - 2026-12-05

### Added
- Execution environments kept between invocations (module state and `/tmp`), one per function version, with
  `/var/task`, `/opt` and `/tmp` paths as on Lambda; a new environment after a code or configuration change.
- Event invoke configuration, asynchronous invocation with retries and destinations (to another simulated function or
  to the `add_destination` hook).
- Function URLs with CORS and invoke-mode validation; permissions and resource policies; layers on `/opt` with
  their limits and list filters; `InvokeWithResponseStream`; provisioned concurrency settings; event source mapping
  records (no delivery).
- [docs/related.md](docs/related.md): the closest projects and what their issue trackers showed.

### Changed
- `Invoke` checks the payload first, with the JSON parser messages of real Lambda.
- A `DryRun` code update answers as a function being restored; `AWS_EXECUTION_ENV` and
  `AWS_LAMBDA_INITIALIZATION_TYPE` may be set by the user; a missing function is reported before layer errors.

### Measured
- New held-out file (47 scenarios, engine frozen first): 34 agree with real Lambda, 97.0% of calls with the same
  outcome; moto 5.2 without Docker 0 of 47 (75.8%). Six of the 13 misses are one topic, the execution role's
  permission to invoke a destination; all are in [docs/limits.md](docs/limits.md).
- The 0.1.0 held-out file: 27 of 40 at 0.1.0, 38 of 40 now (it was used for fixes, so it is no longer held out).

## [0.1.0] - 2026-12-05

First version.

### Added
- `Simulator`: AWS Lambda behind boto3's own clients, through botocore's
  `before-call` event.
- 21 operations: functions, code and configuration updates, versions, aliases, Invoke, concurrency, tags
  ([reference](docs/reference.md)), with Python handlers run in a child process.
- Recordings of real AWS Lambda as the test suite; scenario files written by Google Gemini, each scored once
  before the engine was changed for it ([comparison](docs/comparison.md)).
- [docs/real-lambda-findings.md](docs/real-lambda-findings.md).

[0.1.0]: https://github.com/phungmanhcuong/aws-lambda-simulator/commits/main
