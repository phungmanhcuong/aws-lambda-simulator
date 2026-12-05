"""Runs inside the child process: load the handler the way the Lambda Python runtime does, call it once, and write
one JSON line with the outcome to the result file. The file names in tracebacks are rewritten to /var/task, the
directory real Lambda unpacks the code into.

    python bootstrap.py <code dir> <handler> <result file>      (the event is read from stdin)
"""
import importlib
import json
import os
import sys
import time
import traceback


class Context:
    def __init__(self, env: dict, deadline: float):
        self.function_name = env["AWS_LAMBDA_FUNCTION_NAME"]
        self.function_version = env["AWS_LAMBDA_FUNCTION_VERSION"]
        self.memory_limit_in_mb = env["AWS_LAMBDA_FUNCTION_MEMORY_SIZE"]
        self.invoked_function_arn = env["_SIM_INVOKED_ARN"]
        self.aws_request_id = env["_SIM_REQUEST_ID"]
        self.log_group_name = env["AWS_LAMBDA_LOG_GROUP_NAME"]
        self.log_stream_name = env["AWS_LAMBDA_LOG_STREAM_NAME"]
        self.identity = None
        self.client_context = None
        self.tenant_id = None
        self._deadline = deadline

    def get_remaining_time_in_millis(self) -> int:
        return max(0, int((self._deadline - time.time()) * 1000))


def frames(tb, root: str) -> list:
    out = []
    for f in traceback.extract_tb(tb):
        name = f.filename
        if name.startswith(root):
            name = "/var/task" + name[len(root):]
        elif "bootstrap.py" in name or "importlib" in name:
            continue
        out.append(f'  File "{name}", line {f.lineno}, in {f.name}\n' + (f"    {f.line}\n" if f.line else ""))
    return out


def fail(exc: BaseException, root: str, request_id: str, with_id: bool = True) -> dict:
    out = {"errorMessage": str(exc), "errorType": type(exc).__name__}
    if with_id:
        out["requestId"] = request_id
    out["stackTrace"] = frames(exc.__traceback__, root)
    return out


def main():
    root, handler, result_path = os.path.realpath(sys.argv[1]), sys.argv[2], sys.argv[3]
    env = os.environ
    request_id = env["_SIM_REQUEST_ID"]
    raw = sys.stdin.buffer.read()
    sys.path.insert(0, root)
    os.chdir(root)

    def done(kind: str, value):
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump({"kind": kind, "value": value}, f)
        sys.stdout.flush()
        sys.exit(0)

    if "." not in handler:
        done("init", {"errorMessage": f"Bad handler '{handler}': not enough values to unpack (expected 2, got 1)",
                      "errorType": "Runtime.MalformedHandlerName", "requestId": "", "stackTrace": []})
    module_name, func_name = handler.rsplit(".", 1)
    try:
        module = importlib.import_module(module_name.replace("/", "."))
    except SyntaxError as e:
        where = "/var/task" + str(e.filename)[len(root):] if str(e.filename).startswith(root) else str(e.filename)
        done("init", {"errorMessage": f"Syntax error in module '{module_name}': {e.msg} ({os.path.basename(where)}, line {e.lineno})",
                      "errorType": "Runtime.UserCodeSyntaxError", "requestId": "",
                      "stackTrace": [f'  File "{where}" Line {e.lineno}\n    {(e.text or "").strip()}\n']})
    except ImportError as e:
        done("init", {"errorMessage": f"Unable to import module '{module_name}': {e}",
                      "errorType": "Runtime.ImportModuleError", "requestId": "", "stackTrace": []})
    except Exception as e:  # noqa: BLE001  (whatever the module raises at import is the function's error)
        done("init", fail(e, root, request_id, with_id=False))
    func = getattr(module, func_name, None)
    if func is None:
        done("init", {"errorMessage": f"Handler '{func_name}' missing on module '{module_name}'",
                      "errorType": "Runtime.HandlerNotFound", "requestId": "", "stackTrace": []})
    try:
        event = json.loads(raw) if raw else {}
    except ValueError as e:
        done("request", str(e))
    context = Context(env, time.time() + float(env["_SIM_TIMEOUT"]))
    try:
        result = func(event, context)
    except Exception as e:  # noqa: BLE001
        done("error", fail(e, root, request_id))
    if isinstance(result, (bytes, bytearray)):
        import base64
        done("bytes", base64.b64encode(bytes(result)).decode())
    try:
        done("ok", json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as e:
        done("error", {"errorMessage": f"Unable to marshal response: {e}", "errorType": "Runtime.MarshalError",
                       "requestId": request_id, "stackTrace": []})


if __name__ == "__main__":
    main()
