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

# What each runtime shows above the user's frames when the module fails while it is imported (recorded on
# python3.11, python3.12 and python3.13); the bootstrap runs on the function's own Python, so its version picks them.
_VERSION = os.environ.get("AWS_EXECUTION_ENV", "").replace("AWS_Lambda_python", "") or "%d.%d" % sys.version_info[:2]
_IMPORT_LINES = {"3.11": (126, 1204, 1176, 1147, 690, 940, 241), "3.12": (90, 1387, 1360, 1331, 935, 999, 488),
                 "3.13": (88, 1404, 1369, 1340, 935, 1027, 488)}
_RUNTIME = _VERSION if _VERSION in _IMPORT_LINES else "3.12"
_L = _IMPORT_LINES[_RUNTIME]
IMPORT_FRAMES = [
    f'  File "/var/lang/lib/python{_RUNTIME}/importlib/__init__.py", line {_L[0]}, in import_module\n'
    '    return _bootstrap._gcd_import(name[level:], package, level)\n',
    f'  File "<frozen importlib._bootstrap>", line {_L[1]}, in _gcd_import\n',
    f'  File "<frozen importlib._bootstrap>", line {_L[2]}, in _find_and_load\n',
    f'  File "<frozen importlib._bootstrap>", line {_L[3]}, in _find_and_load_unlocked\n',
    f'  File "<frozen importlib._bootstrap>", line {_L[4]}, in _load_unlocked\n',
    f'  File "<frozen importlib._bootstrap_external>", line {_L[5]}, in exec_module\n',
    f'  File "<frozen importlib._bootstrap>", line {_L[6]}, in _call_with_frames_removed\n']
# The one frame the runtime shows when the handler could not even be called (not callable, wrong arguments).
CALL_FRAME = (f'  File "/var/lang/lib/python{_RUNTIME}/site-packages/awslambdaric/bootstrap.py", line 178, in '
              'handle_event_request\n    response = request_handler(event, lambda_context)\n')
# A handler whose module name is empty ('.handler'): importlib stops in _sanity_check (recorded per runtime)
_EMPTY = {"3.11": (1201, 1114), "3.12": (1384, 1298), "3.13": (1401, 1301)}[_RUNTIME]
EMPTY_FRAMES = IMPORT_FRAMES[:1] + [f'  File "<frozen importlib._bootstrap>", line {_EMPTY[0]}, in _gcd_import\n',
                                    f'  File "<frozen importlib._bootstrap>", line {_EMPTY[1]}, in _sanity_check\n']
# python3.11 writes the result with non-ASCII characters escaped; 3.12 and later write them as they are
ASCII = _RUNTIME == "3.11"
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
    __module__ = "awslambdaric.lambda_context"      # where the runtime's class lives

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
    layer = MOUNTS.get("/opt")
    for f in traceback.extract_tb(tb):
        if layer and f.filename.startswith(os.path.realpath(layer) + "/"):   # a layer's file is shown under /opt
            name = "/opt" + f.filename[len(os.path.realpath(layer)):]
        elif f.filename.startswith("/opt/") and layer and os.path.exists(real_path(f.filename)):
            name = f.filename                         # a layer's file, seen through its /opt mount
        elif f.filename.startswith("/var/task/"):
            name = f.filename
        elif f.filename.startswith(root):
            name = "/var/task" + f.filename[len(root):]
        else:
            continue                                  # the runtime's own frames (and the host's) are not shown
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
    seen: set = set()

    def convert(o):
        if isinstance(o, (dict, list, tuple)):
            if id(o) in seen:                        # simplejson's check_circular
                raise ValueError("Circular reference detected")
            seen.add(id(o))
            try:
                if isinstance(o, tuple) and hasattr(o, "_asdict"):
                    return {k: convert(v) for k, v in o._asdict().items()}
                if isinstance(o, dict):
                    return {k: convert(v) for k, v in o.items()}
                return [convert(v) for v in o]
            finally:
                seen.discard(id(o))
        if isinstance(o, Decimal):
            return MARK + str(o) + "@@"
        return o

    text = json.dumps(convert(result), ensure_ascii=ASCII)
    if MARK in text:
        import re
        text = re.sub('"' + MARK + r'([^"@]*)@@"', lambda m: m.group(1), text)
    return text


MOUNTS: dict = {}           # the paths a function sees (/var/task, /opt, /tmp) -> local directories


def real_path(p):
    """The local path for a path the function sees. A path already in a local folder is kept: on Linux the folders
    live under /tmp, a mount point itself, and tempfile hands out their paths, which would be mapped once more."""
    try:
        s = os.fspath(p)
    except TypeError:
        return p
    text = s.decode() if isinstance(s, bytes) else s
    if any(text == local or text.startswith(local + "/") for local in MOUNTS.values()):
        return p
    for virtual, local in MOUNTS.items():
        if text == virtual or text.startswith(virtual + "/"):
            mapped = local + text[len(virtual):]
            return mapped.encode() if isinstance(s, bytes) else mapped
    return p


def install_mounts():
    """Make /var/task, /opt and /tmp what they are on Lambda: file calls and imports go to the local directories."""
    _mount_file_calls()
    _mount_imports()


def _mount_file_calls():
    """open, os and tempfile calls on a Lambda path use the local path; /var/task and /opt are read-only."""
    import builtins
    import io

    remap = real_path

    def wrap(f, *at):
        def inner(*args, **kw):
            args = list(args)
            for n in at:
                if n < len(args):
                    args[n] = remap(args[n])
            return f(*args, **kw)
        inner.__wrapped__ = f
        return inner

    import errno

    def read_only(path, writing: bool):
        """/var/task and /opt are read-only on Lambda: a write there is OSError (EROFS)."""
        try:
            text = os.fsdecode(os.fspath(path))
        except TypeError:
            return
        if writing and any(text == v or text.startswith(v + "/") for v in ("/var/task", "/opt")):
            raise OSError(errno.EROFS, "Read-only file system", text)

    def guarded_open(f):
        def inner(file, mode="r", *args, **kw):
            read_only(file, any(c in str(kw.get("mode", mode)) for c in "wax+"))
            return f(real_path(file), mode, *args, **kw)
        inner.__wrapped__ = f
        return inner

    def guarded_os_open(f):
        def inner(path, flags, *args, **kw):
            read_only(path, bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))
            return f(real_path(path), flags, *args, **kw)
        inner.__wrapped__ = f
        return inner

    def guarded_change(f):
        def inner(path, *args, **kw):
            read_only(path, True)
            return f(real_path(path), *args, **kw)
        inner.__wrapped__ = f
        return inner

    builtins.open = io.open = guarded_open(io.open)
    for name in ("stat", "lstat", "listdir", "scandir", "access", "readlink"):
        if hasattr(os, name):
            setattr(os, name, wrap(getattr(os, name), 0))
    os.open = guarded_os_open(os.open)
    for name in ("remove", "unlink", "mkdir", "rmdir", "chmod", "utime", "truncate"):
        if hasattr(os, name):
            setattr(os, name, guarded_change(getattr(os, name)))
    for name in ("rename", "replace", "link", "symlink"):
        setattr(os, name, wrap(getattr(os, name), 0, 1))
    import tokenize
    tokenize.open = wrap(tokenize.open, 0)         # source lines of tracebacks are read through it
    import tempfile
    tempfile.tempdir = MOUNTS.get("/tmp")
    os.getcwd = lambda: "/var/task"


def _mount_imports():
    """Modules under a Lambda path on sys.path are found in the local directory and keep their Lambda path."""
    import importlib.abc
    import importlib.machinery
    import io

    class Loader(importlib.machinery.SourceFileLoader):
        """Loads a module whose path is a Lambda path from the local file behind it."""
        def get_data(self, path):
            with io.FileIO(real_path(path), "r") as f:
                return f.read()

        def path_stats(self, path):
            st = os.stat(path)
            return {"mtime": st.st_mtime, "size": st.st_size}

    class Finder(importlib.abc.MetaPathFinder):
        def __init__(self, virtual: str):
            self.virtual = virtual
            self.local = importlib.machinery.FileFinder(real_path(virtual), (
                importlib.machinery.ExtensionFileLoader, importlib.machinery.EXTENSION_SUFFIXES),
                (importlib.machinery.SourceFileLoader, importlib.machinery.SOURCE_SUFFIXES))

        def find_spec(self, fullname, target=None):
            spec = self.local.find_spec(fullname, target)
            if spec is None or not isinstance(spec.loader, importlib.machinery.SourceFileLoader):
                return spec                                # extension modules keep their local path
            local_dir = real_path(self.virtual)
            origin = self.virtual + spec.origin[len(local_dir):]
            out = importlib.machinery.ModuleSpec(fullname, Loader(fullname, origin), origin=origin,
                                                 is_package=spec.submodule_search_locations is not None)
            if spec.submodule_search_locations is not None:
                out.submodule_search_locations = [self.virtual + d[len(local_dir):] for d in spec.submodule_search_locations]
            out.has_location = True
            return out

        def invalidate_caches(self):
            self.local.invalidate_caches()

    def hook(path):
        if path != real_path(path) and os.path.isdir(path):
            return Finder(path)
        raise ImportError("not a Lambda path")

    sys.path_hooks.insert(0, hook)
    sys.path_importer_cache.clear()


def enter_environment(root: str) -> dict:
    """Make this process look like a Lambda execution environment for the code in root: its environment, mounts,
    working directory, sys.path and OS. Returns the environment it started with, the simulator's variables included."""
    env = dict(os.environ)
    for key in [k for k in os.environ if k.startswith("_SIM_") or k == "__CF_USER_TEXT_ENCODING"]:
        del os.environ[key]       # the simulator's own, and the one macOS adds to every process: not for the handler
    MOUNTS["/var/task"] = root
    if env.get("_SIM_OPT"):
        MOUNTS["/opt"] = env["_SIM_OPT"]
    if env.get("_SIM_TMP"):
        MOUNTS["/tmp"] = env["_SIM_TMP"]
    os.chdir(root)
    # as on Lambda: the layers' site-packages of the function's runtime, then /opt/python, with or without layers;
    # a directory that does not exist is listed once more at the end (recorded with none, one or both present).
    # Checked before the mounts are installed: on Linux the local folders live under /tmp, itself a mount point,
    # and a mapped path would be mapped once more.
    runtime = os.environ.get("AWS_EXECUTION_ENV", "").replace("AWS_Lambda_python", "") or "3.12"
    site_dir, opt_dir = f"/opt/python/lib/python{runtime}/site-packages", "/opt/python"
    if env.get("_SIM_BOTO3"):                 # boto3 of the parent process, where the runtime's own is on Lambda
        MOUNTS["/var/runtime"] = env["_SIM_BOTO3"]
        sys.path[:] = [env["_SIM_BOTO3"] if d == "/var/runtime" else d for d in sys.path]
    missing = [d for d in (site_dir, opt_dir) if not (env.get("_SIM_OPT") and os.path.isdir(real_path(d)))]
    install_mounts()
    sys.path.insert(0, "/var/task")
    sys.path.insert(1, site_dir)
    sys.path.insert(2, opt_dir)
    sys.path.extend(missing)
    import platform  # the runtime's OS: Amazon Linux 2 (3.11), 2023 (3.12+)
    platform.libc_ver = lambda *a, **k: ("glibc", "2.26" if _RUNTIME == "3.11" else "2.34")
    return env


def main():
    """One execution environment: the module is loaded on the first request and kept for the next ones. Requests come
    as JSON lines on stdin; for each one the result goes to its result file and a line to the done pipe."""
    root, handler, done_fd = os.path.realpath(sys.argv[1]), sys.argv[2], int(sys.argv[3])
    services = load_services() if os.environ.get("_SIM_SERVICES") else None
    env = enter_environment(root)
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

    asking = threading.Lock()

    def ask(call: str) -> bytes:
        """Send a boto3 call to the parent process and wait for its answer; it answers one call at a time."""
        with asking:
            with lock:
                rest = f"call {call}\n".encode()
                while rest:
                    rest = rest[os.write(done_fd, rest):]
            return requests.readline()

    if services is not None:
        services.install(env["_SIM_SERVICES"].split(","), ask)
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
            state["func"], error = load_handler(handler, root)
            if error:
                finish("init", error, end=True)
        func = state["func"]
        raw = __import__("base64").b64decode(req["payload"])
        try:
            event = json.loads(raw) if raw else {}
        except ValueError as e:
            finish("request", "Unable to unmarshal input: " + unmarshal_message(raw, e))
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
        send_result(result, request_id, finish)


def load_services():
    """services.py, the file beside this one, under a name no handler uses."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("_lambda_simulator_services", os.path.join(os.path.dirname(
        os.path.abspath(__file__)), "services.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_handler(handler: str, root: str) -> tuple:
    """(the handler function, None), or (None, the error the runtime answers every request with when it cannot load
    the handler from the code in root)."""
    if "." not in handler:
        return None, {"errorMessage": f"Bad handler '{handler}': not enough values to unpack (expected 2, got 1)",
                      "errorType": "Runtime.MalformedHandlerName", "requestId": "", "stackTrace": []}
    module_name, _, func_name = handler.rpartition(".")
    try:
        module = importlib.import_module(module_name.replace("/", "."))
    except SyntaxError as e:
        where = "/var/task" + str(e.filename)[len(root):] if str(e.filename).startswith(root) else str(e.filename)
        return None, {"errorMessage": f"Syntax error in module '{module_name}': {e.msg} ({os.path.basename(where)}, "
                                      f"line {e.lineno})",
                      "errorType": "Runtime.UserCodeSyntaxError", "requestId": "",
                      "stackTrace": [f'  File "{where}" Line {e.lineno}\n    {(e.text or "").strip()}\n']}
    except ImportError as e:
        stdlib = os.path.dirname(os.__file__)          # the runtime's standard library is under /var/lang
        return None, {"errorMessage": f"Unable to import module '{module_name}': "
                                      + str(e).replace(stdlib, f"/var/lang/lib/python{_RUNTIME}"),
                      "errorType": "Runtime.ImportModuleError", "requestId": "", "stackTrace": []}
    except Exception as e:  # noqa: BLE001  (whatever the module raises while it is imported is the function's error)
        return None, {"errorMessage": str(e), "errorType": type(e).__name__, "requestId": "",
                      "stackTrace": EMPTY_FRAMES if isinstance(e, ValueError) and str(e) == "Empty module name"
                      else IMPORT_FRAMES + user_frames(e.__traceback__, root)}
    if not hasattr(module, func_name):
        return None, {"errorMessage": f"Handler '{func_name}' missing on module '{module_name}'",
                      "errorType": "Runtime.HandlerNotFound", "requestId": "", "stackTrace": []}
    return getattr(module, func_name), None


def unmarshal_message(raw: bytes, e: ValueError) -> str:
    """Why the event is not JSON, as the runtime's parser says it: for extra data, the whole stretch that is left over."""
    if getattr(e, "msg", "") != "Extra data":
        return str(e)
    text = raw.decode(errors="replace")

    def place(pos: int) -> str:
        return f"line {text.count(chr(10), 0, pos) + 1} column {pos - (text.rfind(chr(10), 0, pos) + 1) + 1}"
    return f"Extra data: {place(e.pos)} - {place(len(text))} (char {e.pos} - {len(text)})"


def send_result(result, request_id: str, finish):
    """The handler's result as the runtime sends it: bytes as base64, the rest as JSON; what JSON cannot hold is a
    MarshalError, and a lone surrogate ends the process."""
    if isinstance(result, bytes):                    # a bytearray is not sent as it is: MarshalError
        import base64
        finish("bytes", base64.b64encode(bytes(result)).decode())
        return
    try:
        text = encode(result)
        text.encode("utf-8")                          # a lone surrogate cannot be sent: the runtime exits
    except UnicodeEncodeError:
        sys.stdout.flush()
        os._exit(1)
    except (TypeError, ValueError) as e:
        finish("error", marshal_error(e, request_id))
        return
    try:
        finish("ok", text)
    except (TypeError, ValueError) as e:
        finish("error", marshal_error(e, request_id))


def marshal_error(e: Exception, request_id: str) -> dict:
    return {"errorMessage": f"Unable to marshal response: {e}", "errorType": "Runtime.MarshalError",
            "requestId": request_id, "stackTrace": []}


io_open = open          # the simulator's own files are not under the function's /tmp
os_open = os.open


if __name__ == "__main__":
    main()
