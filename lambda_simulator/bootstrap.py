"""Runs inside the child process: load the handler the way the Lambda Python runtime does, call it once, and write
one JSON line with the outcome to the result file. File names in tracebacks are rewritten to /var/task, the
directory real Lambda unpacks the code into.

    python bootstrap.py <code dir> <handler> <result file>      (the event is read from stdin)
"""
import importlib
import json
import os
import sys
import threading
import time
import traceback
from decimal import Decimal

# What the python3.12 runtime shows above the user's frames when the module fails while it is imported.
IMPORT_FRAMES = [
    '  File "/var/lang/lib/python3.12/importlib/__init__.py", line 90, in import_module\n'
    '    return _bootstrap._gcd_import(name[level:], package, level)\n',
    '  File "<frozen importlib._bootstrap>", line 1387, in _gcd_import\n',
    '  File "<frozen importlib._bootstrap>", line 1360, in _find_and_load\n',
    '  File "<frozen importlib._bootstrap>", line 1331, in _find_and_load_unlocked\n',
    '  File "<frozen importlib._bootstrap>", line 935, in _load_unlocked\n',
    '  File "<frozen importlib._bootstrap_external>", line 999, in exec_module\n',
    '  File "<frozen importlib._bootstrap>", line 488, in _call_with_frames_removed\n']
# The one frame the runtime shows when the handler could not even be called (not callable, wrong arguments).
CALL_FRAME = ('  File "/var/lang/lib/python3.12/site-packages/awslambdaric/bootstrap.py", line 178, in '
              'handle_event_request\n    response = request_handler(event, lambda_context)\n')
MARK = "@@lambda-simulator-decimal:"


class CognitoIdentity:
    cognito_identity_id = None
    cognito_identity_pool_id = None


class ClientContext:
    def __init__(self, data: dict):
        self.custom = data.get("custom")
        self.env = data.get("env")
        self.client = data.get("client")


class LambdaContext:
    def __init__(self, env: dict, deadline: float):
        self.function_name = env["AWS_LAMBDA_FUNCTION_NAME"]
        self.function_version = env["AWS_LAMBDA_FUNCTION_VERSION"]
        self.memory_limit_in_mb = env["AWS_LAMBDA_FUNCTION_MEMORY_SIZE"]
        self.invoked_function_arn = env["_SIM_INVOKED_ARN"]
        self.aws_request_id = env["_SIM_REQUEST_ID"]
        self.log_group_name = env["AWS_LAMBDA_LOG_GROUP_NAME"]
        self.log_stream_name = env["AWS_LAMBDA_LOG_STREAM_NAME"]
        self.identity = CognitoIdentity()
        self.client_context = None
        if env.get("_SIM_CLIENT_CONTEXT"):
            import base64
            self.client_context = ClientContext(json.loads(base64.b64decode(env["_SIM_CLIENT_CONTEXT"])))
        self.tenant_id = None
        self.w3c = None
        self._deadline = deadline

    def log(self, message):
        sys.stdout.write(str(message))

    def get_remaining_time_in_millis(self) -> int:
        return max(0, int((self._deadline - time.time()) * 1000))


def user_frames(tb, root: str) -> list:
    """The traceback as the runtime prints it: only frames of the function's own files, under /var/task."""
    lines = []
    for f in traceback.extract_tb(tb):
        if f.filename.startswith(root):
            name = "/var/task" + f.filename[len(root):]
            lines.append(f'  File "{name}", line {f.lineno}, in {f.name}\n' + (f"    {f.line}\n" if f.line else ""))
    out, i = [], 0
    while i < len(lines):               # as Python prints a recursion: three equal frames, then a count
        j = i
        while j < len(lines) and lines[j] == lines[i]:
            j += 1
        out += lines[i:min(j, i + 3)]
        if j - i > 3:
            more = j - i - 3
            out.append(f"  [Previous line repeated {more} more time{'s' if more > 1 else ''}]\n")
        i = j
    return out


def encode(result) -> str:
    """JSON as the runtime writes it (simplejson): Decimal as a number with its digits, a namedtuple as an object,
    NaN and Infinity as bare words, non-ASCII text as it is."""
    def convert(o):
        if isinstance(o, tuple) and hasattr(o, "_asdict"):
            return {k: convert(v) for k, v in o._asdict().items()}
        if isinstance(o, dict):
            return {k: convert(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [convert(v) for v in o]
        if isinstance(o, Decimal):
            return MARK + str(o) + "@@"
        return o

    text = json.dumps(convert(result), ensure_ascii=False)
    if MARK in text:
        import re
        text = re.sub('"' + MARK + r'([^"@]*)@@"', lambda m: m.group(1), text)
    return text


def main():
    root, handler, result_path = os.path.realpath(sys.argv[1]), sys.argv[2], sys.argv[3]
    env = dict(os.environ)
    for key in [k for k in os.environ if k.startswith("_SIM_")]:      # the simulator's own: not for the handler to see
        del os.environ[key]
    request_id = env["_SIM_REQUEST_ID"]
    raw = sys.stdin.buffer.read()
    sys.path.insert(0, root)
    for layer in [d for d in env.get("_SIM_LAYERS", "").split(os.pathsep) if d]:       # /opt/python on real Lambda
        sys.path.insert(1, layer)
    os.chdir(root)
    lock = threading.Lock()

    def done(kind: str, value):
        with lock:
            with open(result_path, "w", encoding="utf-8") as f:
                json.dump({"kind": kind, "value": value}, f)
            sys.stdout.flush()
            os._exit(0)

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
    except Exception as e:  # noqa: BLE001  (whatever the module raises while it is imported is the function's error)
        done("init", {"errorMessage": str(e), "errorType": type(e).__name__, "requestId": "",
                      "stackTrace": IMPORT_FRAMES + user_frames(e.__traceback__, root)})
    if not hasattr(module, func_name):
        done("init", {"errorMessage": f"Handler '{func_name}' missing on module '{module_name}'",
                      "errorType": "Runtime.HandlerNotFound", "requestId": "", "stackTrace": []})
    func = getattr(module, func_name)
    try:
        event = json.loads(raw) if raw else {}
    except ValueError as e:
        message = str(e)
        if getattr(e, "msg", "") == "Extra data":         # the runtime's parser names the whole stretch that is left over
            text = raw.decode(errors="replace")

            def place(pos: int) -> str:
                return f"line {text.count(chr(10), 0, pos) + 1} column {pos - (text.rfind(chr(10), 0, pos) + 1) + 1}"
            message = f"Extra data: {place(e.pos)} - {place(len(text))} (char {e.pos} - {len(text)})"
        done("request", "Unable to unmarshal input: " + message)
    limit = float(env["_SIM_TIMEOUT"])        # the function's Timeout starts here: importing the module is not counted
    watchdog = threading.Timer(limit, lambda: done("timeout", None))
    watchdog.daemon = True
    watchdog.start()
    context = LambdaContext(env, time.time() + limit)

    def call(depth: int):
        # the real runtime calls the handler five frames deep; a RecursionError's repeat count depends on that
        return func(event, context) if depth == 0 else call(depth - 1)

    try:
        result = call(2)
    except Exception as e:  # noqa: BLE001
        frames = user_frames(e.__traceback__, root)
        done("error", {"errorMessage": str(e), "errorType": type(e).__name__, "requestId": request_id,
                       "stackTrace": frames or [CALL_FRAME]})
    except SystemExit as e:
        sys.stdout.flush()
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        os._exit(code)
    watchdog.cancel()
    if isinstance(result, (bytes, bytearray)):
        import base64
        done("bytes", base64.b64encode(bytes(result)).decode())
    try:
        done("ok", encode(result))
    except (TypeError, ValueError) as e:
        done("error", {"errorMessage": f"Unable to marshal response: {e}", "errorType": "Runtime.MarshalError",
                       "requestId": request_id, "stackTrace": []})


if __name__ == "__main__":
    main()
