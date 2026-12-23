# How it works

## The hook

botocore emits a `before-call` event after it has validated the parameters and built the request. A handler that
returns a response is used instead of sending the request. The simulator registers such a handler on every Lambda
client the first time the client makes a call.

```mermaid
sequenceDiagram
    autonumber
    participant Code as your code
    participant Boto as botocore client
    participant Sim as simulator
    participant Child as child process
    Code->>Boto: lam.invoke(FunctionName="price:live", Payload=...)
    Boto->>Boto: validate parameters against the Lambda model
    Boto->>Sim: before-call
    Sim->>Sim: resolve name, alias and version
    Sim->>Child: python bootstrap.py <code dir> <handler>, event on stdin
    Child->>Child: import the module, call handler(event, context)
    Child-->>Sim: result or error as JSON, printed output
    Sim-->>Boto: (HTTP status, parsed response with Payload)
    Boto-->>Code: response, or ClientError / ResourceNotFoundException
```

## The parts

| Module | Role |
|---|---|
| `engine.py` | functions, versions and aliases; one method per operation, `op_<OperationName>`; starts the child process |
| `extras.py`, `more.py`, `layers.py` | the other operations, as mixins of the engine: invoke configs, URLs, permissions, streams, provisioned concurrency; recursion and runtime configs, code from S3; layers |
| `sources.py`, `patterns.py` | event source mappings: `poll()`, the event documents, filter patterns |
| `services.py` | boto3 inside a handler: the child sends the call through its pipe, the parent makes it |
| `common.py` | the account id and the errors every operation answers with (`LambdaError`, `NotSimulated`) |
| `payload.py` | checks an Invoke payload as Lambda's JSON parser does |
| `bootstrap.py` | runs in the child: loads the handler as the Lambda Python runtime does, builds the context, formats errors |
| `hook.py` | the botocore hook and the `Simulator` class |

The zip of each code version is unpacked once into a temporary directory, which `stop()` removes. Paths of that
directory appear as `/var/task/...` in stack traces, as on real Lambda.

## From real Lambda to tests

1. A **scenario** is data: a list of operations with their parameters; handler sources are part of the scenario and
   are zipped the same way for every target (`tests/fixtures/scenarios`).
2. The scenario is run once against **real AWS Lambda** (runtime python3.12) and the responses are recorded
   (`tests/fixtures/real`), with function names replaced by placeholders, dates, the account id, code locations and
   log tails removed, and revision ids replaced by numbered symbols. Payloads are kept as text, with request ids
   replaced.
3. `tests/test_real.py` runs every scenario in a fresh simulator, masks the result the same way and compares it with
   the recording, call by call.

Scenario files named `gemini_*` and `holdout_*` were written by Google Gemini, asked for cases an emulator is likely
to get wrong. Each was scored once before the engine was changed for it; the held-out files were scored once and the
engine was not changed afterwards.
