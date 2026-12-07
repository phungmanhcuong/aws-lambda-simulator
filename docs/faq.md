# FAQ

## Can my handler call other AWS services?

The handler runs in a separate process: the simulator does not intercept its boto3 calls, and your shell's AWS
credentials are removed from its environment. Give the handler dummy credentials and an `endpoint_url` from an
environment variable, or keep those calls out of the handler body in tests.

## Node.js, Java, container images?

Not simulated: `CreateFunction` accepts the runtime names (as Lambda does), `Invoke` raises `NotSimulated`.
Container images (`PackageType="Image"`) raise `NotSimulated` at creation.

## Which Python runs my handler?

The runtime's own Python when it is installed (found on the path, in pyenv or uv): python3.11 to 3.14. Otherwise
the Python of the tests. `Simulator(python=...)` forces one interpreter for every function.

## Does it work with aioboto3?

No: the hook is on the synchronous botocore client.

## Are permissions, concurrency limits and recursion detection enforced?

Stored and returned as Lambda returns them, not enforced ([limits](limits.md)).

## Can I make a call fail?

Return or raise from the handler: unhandled exceptions come back as `FunctionError: Unhandled` with Lambda's error
document; a handler that runs past `Timeout` comes back as `Sandbox.Timedout`.
