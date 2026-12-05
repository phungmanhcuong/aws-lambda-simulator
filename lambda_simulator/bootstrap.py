"""Runs inside the child process, one per execution environment: load the handler the way the Lambda Python runtime
does and answer requests until the environment is retired. File names in tracebacks are rewritten to /var/task, the
directory real Lambda unpacks the code into.

    python bootstrap.py <code dir> <handler> <done fd>      (requests are JSON lines on stdin)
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


class Client:
    def __init__(self, data: dict):
        self.installation_id = data.get("installation_id")
        self.app_title = data.get("app_title")
        self.app_version_name = data.get("app_version_name")
        self.app_version_code = data.get("app_version_code")
        self.app_package_name = data.get("app_package_name")


class ClientContext:
    def __init__(self, data: dict):
        self.custom = data.get("custom")
        self.env = data.get("env")
        self.client = Client(data["client"]) if isinstance(data.get("client"), dict) else None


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


def map_tmp(tmp: str):
    """/tmp of the function is a directory of its own environment, as each Lambda execution environment has one."""
    import builtins
    import io

    def remap(p):
        try:
            s = os.fspath(p)
        except TypeError:
            return p
        if isinstance(s, bytes):
            return (tmp.encode() + s[4:]) if s == b"/tmp" or s.startswith(b"/tmp/") else p
        return (tmp + s[4:]) if s == "/tmp" or s.startswith("/tmp/") else p

    def wrap(f, *at):
        def inner(*args, **kw):
            args = list(args)
            for n in at:
                if n < len(args):
                    args[n] = remap(args[n])
            return f(*args, **kw)
        inner.__wrapped__ = f
        return inner

    builtins.open = io.open = wrap(io.open, 0)
    for name in ("open", "stat", "lstat", "listdir", "scandir", "remove", "unlink", "mkdir", "rmdir", "access", "chmod",
                 "utime", "truncate", "readlink"):
        if hasattr(os, name):
            setattr(os, name, wrap(getattr(os, name), 0))
    for name in ("rename", "replace", "link", "symlink"):
        setattr(os, name, wrap(getattr(os, name), 0, 1))
    import tempfile
    tempfile.tempdir = tmp


def main():
    """One execution environment: the module is loaded on the first request and kept for the next ones. Requests come
    as JSON lines on stdin; for each one the result goes to its result file and a line to the done pipe."""
    root, handler, done_fd = os.path.realpath(sys.argv[1]), sys.argv[2], int(sys.argv[3])
    env = dict(os.environ)
    for key in [k for k in os.environ if k.startswith("_SIM_")]:      # the simulator's own: not for the handler to see
        del os.environ[key]
    sys.path.insert(0, root)
    for layer in [d for d in env.get("_SIM_LAYERS", "").split(os.pathsep) if d]:       # /opt/python on real Lambda
        sys.path.insert(1, layer)
    os.chdir(root)
    if env.get("_SIM_TMP"):
        map_tmp(env["_SIM_TMP"])
    requests = os.fdopen(os.dup(0), "rb")
    lock = threading.Lock()
    state = {"func": None, "request": None}

    def finish(kind: str, value, end: bool = False):
        with lock:
            sys.stdout.flush()
            sys.stderr.flush()
            with io_open(state["request"]["result"], "w", encoding="utf-8") as f:
                json.dump({"kind": kind, "value": value}, f)
            os.write(done_fd, b"done\n")
            if end:
                os._exit(0)

    def init(module_name: str, func_name: str):
        if "." not in handler:
            finish("init", {"errorMessage": f"Bad handler '{handler}': not enough values to unpack (expected 2, got 1)",
                            "errorType": "Runtime.MalformedHandlerName", "requestId": "", "stackTrace": []}, end=True)
        try:
            module = importlib.import_module(module_name.replace("/", "."))
        except SyntaxError as e:
            where = "/var/task" + str(e.filename)[len(root):] if str(e.filename).startswith(root) else str(e.filename)
            finish("init", {"errorMessage": f"Syntax error in module '{module_name}': {e.msg} ({os.path.basename(where)}, line {e.lineno})",
                            "errorType": "Runtime.UserCodeSyntaxError", "requestId": "",
                            "stackTrace": [f'  File "{where}" Line {e.lineno}\n    {(e.text or "").strip()}\n']}, end=True)
        except ImportError as e:
            finish("init", {"errorMessage": f"Unable to import module '{module_name}': {e}",
                            "errorType": "Runtime.ImportModuleError", "requestId": "", "stackTrace": []}, end=True)
        except Exception as e:  # noqa: BLE001  (whatever the module raises while it is imported is the function's error)
            finish("init", {"errorMessage": str(e), "errorType": type(e).__name__, "requestId": "",
                            "stackTrace": IMPORT_FRAMES + user_frames(e.__traceback__, root)}, end=True)
        if not hasattr(module, func_name):
            finish("init", {"errorMessage": f"Handler '{func_name}' missing on module '{module_name}'",
                            "errorType": "Runtime.HandlerNotFound", "requestId": "", "stackTrace": []}, end=True)
        return getattr(module, func_name)

    while True:
        line = requests.readline()
        if not line:
            os._exit(0)
        req = json.loads(line)
        state["request"] = req
        log = os_open(req["log"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # this invocation's output
        os.dup2(log, 1)
        os.dup2(log, 2)
        os.close(log)
        request_id = req["request_id"]
        if state["func"] is None:
            module_name, _, func_name = handler.rpartition(".") if "." in handler else (handler, "", "")
            state["func"] = init(module_name, func_name)
        func = state["func"]
        raw = __import__("base64").b64decode(req["payload"])
        try:
            event = json.loads(raw) if raw else {}
        except ValueError as e:
            message = str(e)
            if getattr(e, "msg", "") == "Extra data":         # the runtime's parser names the whole stretch that is left over
                text = raw.decode(errors="replace")

                def place(pos: int) -> str:
                    return f"line {text.count(chr(10), 0, pos) + 1} column {pos - (text.rfind(chr(10), 0, pos) + 1) + 1}"
                message = f"Extra data: {place(e.pos)} - {place(len(text))} (char {e.pos} - {len(text)})"
            finish("request", "Unable to unmarshal input: " + message)
            continue
        limit = float(req["timeout"])         # the function's Timeout starts here: importing the module is not counted
        watchdog = threading.Timer(limit, lambda: finish("timeout", None, end=True))
        watchdog.daemon = True
        watchdog.start()
        env["_SIM_REQUEST_ID"], env["_SIM_INVOKED_ARN"] = request_id, req["invoked_arn"]
        env["_SIM_CLIENT_CONTEXT"] = req.get("client_context") or ""
        context = LambdaContext(env, time.time() + limit)

        def call(depth: int):
            # the real runtime calls the handler five frames deep; a RecursionError's repeat count depends on that
            return func(event, context) if depth == 0 else call(depth - 1)

        try:
            result = call(2)
        except Exception as e:  # noqa: BLE001
            watchdog.cancel()
            frames = user_frames(e.__traceback__, root)
            finish("error", {"errorMessage": str(e), "errorType": type(e).__name__, "requestId": request_id,
                             "stackTrace": frames or [CALL_FRAME]})
            continue
        except SystemExit as e:
            sys.stdout.flush()
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            os._exit(code)
        watchdog.cancel()
        if isinstance(result, (bytes, bytearray)):
            import base64
            finish("bytes", base64.b64encode(bytes(result)).decode())
            continue
        try:
            finish("ok", encode(result))
        except (TypeError, ValueError) as e:
            finish("error", {"errorMessage": f"Unable to marshal response: {e}", "errorType": "Runtime.MarshalError",
                             "requestId": request_id, "stackTrace": []})


io_open = open          # the simulator's own files are not under the function's /tmp
os_open = os.open


if __name__ == "__main__":
    main()
