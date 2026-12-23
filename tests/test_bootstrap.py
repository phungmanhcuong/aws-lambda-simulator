"""The parts of the child-process bootstrap, called in this process: the traceback as the runtime prints it, the
result as the runtime writes it, the context object, and the /var/task, /opt and /tmp mounts.

Written as stories (mockkit): Given / When / Then."""
import base64
import builtins
import collections
import errno
import io
import json
import os
import platform
import sys
import tempfile
import time
import tokenize
from decimal import Decimal
from pathlib import Path

import pytest
from mockkit.story import feature

from lambda_simulator import bootstrap

pytestmark = feature("Inside the function's process")

ENV = {"AWS_LAMBDA_FUNCTION_NAME": "fn", "AWS_LAMBDA_FUNCTION_VERSION": "$LATEST",
       "AWS_LAMBDA_FUNCTION_MEMORY_SIZE": "128", "_SIM_INVOKED_ARN": "arn:aws:lambda:us-east-1:123456789012:function:fn",
       "_SIM_REQUEST_ID": "req-1", "AWS_LAMBDA_LOG_GROUP_NAME": "/aws/lambda/fn",
       "AWS_LAMBDA_LOG_STREAM_NAME": "2026/01/01/[$LATEST]simulated"}


def raised(path: str, source: str, call: str = "handler()"):
    """The traceback of `call` on code compiled as the file `path`."""
    scope: dict = {}
    exec(compile(source, path, "exec"), scope)
    try:
        eval(call, scope)
    except Exception as e:  # noqa: BLE001
        return e.__traceback__
    raise AssertionError("the code did not raise")


# ------------------------------------------------------------------------------------------------ user_frames
def test_user_frames_shows_only_the_functions_files_under_var_task(story, tmp_path):
    """A stack trace shows the function's files where Lambda has them."""
    story.given("an error raised two calls deep in handler.py")
    root = os.path.realpath(tmp_path)
    source = "def inner():\n    raise ValueError('no')\n\n\ndef handler():\n    return inner()\n"
    Path(root, "handler.py").write_text(source)
    with story.when("its traceback is written") as frames:
        frames.value = bootstrap.user_frames(raised(root + "/handler.py", source), root)
    with story.then("both frames are there, under /var/task"):
        assert frames.value == ['  File "/var/task/handler.py", line 6, in handler\n    return inner()\n',
                                '  File "/var/task/handler.py", line 2, in inner\n    raise ValueError(\'no\')\n']


def test_user_frames_keeps_var_task_paths_and_drops_everything_else(story, tmp_path):
    """Frames of the simulator or the standard library are not shown."""
    story.given("an error in a file elsewhere, and one in a file under /var/task")
    source = "def handler():\n    raise KeyError('k')\n"
    outside, inside = raised(str(tmp_path / "elsewhere.py"), source), raised("/var/task/app.py", source)
    with story.then("the first has no frames"):
        assert bootstrap.user_frames(outside, "/nowhere") == []
    with story.then("the second has one"):
        assert bootstrap.user_frames(inside, "/nowhere") == ['  File "/var/task/app.py", line 2, in handler\n']


@pytest.mark.parametrize("depth,count", [(5, "  [Previous line repeated 1 more time]\n"),
                                         (10, "  [Previous line repeated 6 more times]\n")])
def test_user_frames_counts_a_recursion_as_python_does(story, tmp_path, depth, count):
    """A deep recursion does not fill the answer."""
    story.given(f"an error raised {depth} calls deep in a recursion")
    root = os.path.realpath(tmp_path)
    source = "def handler(n):\n    if n == 1:\n        raise RuntimeError('deep')\n    return handler(n - 1)\n"
    Path(root, "handler.py").write_text(source)
    with story.when("its traceback is written") as frames:
        frames.value = bootstrap.user_frames(raised(root + "/handler.py", source, f"handler({depth})"), root)
    with story.then("the repeated line is shown three times, then counted"):
        again = '  File "/var/task/handler.py", line 4, in handler\n    return handler(n - 1)\n'
        assert frames.value == [again] * 3 + [count, '  File "/var/task/handler.py", line 3, in handler\n'
                                                     "    raise RuntimeError('deep')\n"]


def test_user_frames_shows_a_layers_file_under_opt(story, tmp_path, monkeypatch):
    """Files of a layer are shown under /opt."""
    story.given("a layer with python/lib.py, whose function raises")
    layer = tmp_path / "layer"
    (layer / "python").mkdir(parents=True)
    source = "def handler():\n    raise OSError('layer')\n"
    (layer / "python" / "lib.py").write_text(source)
    monkeypatch.setitem(bootstrap.MOUNTS, "/opt", str(layer))
    with story.then("the layer's local file is shown under /opt, with its source line"):
        local = raised(os.path.realpath(layer) + "/python/lib.py", source)
        assert bootstrap.user_frames(local, "/nowhere") == ['  File "/opt/python/lib.py", line 2, in handler\n'
                                                            "    raise OSError('layer')\n"]
    with story.then("so is the same file seen through /opt"):
        mounted = raised("/opt/python/lib.py", source)
        assert bootstrap.user_frames(mounted, "/nowhere") == ['  File "/opt/python/lib.py", line 2, in handler\n']
    with story.then("a file the layer does not have is not shown"):
        assert bootstrap.user_frames(raised("/opt/python/other.py", source), "/nowhere") == []


# ----------------------------------------------------------------------------------------------------- encode
@pytest.mark.parametrize("value, text", [
    ({"price": Decimal("1.10"), "big": Decimal("12345678901234567890.5")}, '{"price": 1.10, "big": 12345678901234567890.5}'),
    ([Decimal("0E-8"), "text", None], '[0E-8, "text", null]'),
    ([float("nan"), float("inf"), float("-inf")], "[NaN, Infinity, -Infinity]"),
], ids=["decimals", "small-decimal", "nan-and-infinity"])
def test_encode_writes_numbers_as_the_runtime_does(story, value, text):
    """A Decimal keeps its digits; NaN and Infinity are bare words."""
    story.given(f"a handler that returns {value}")
    with story.when("the result is written") as written:
        written.value = bootstrap.encode(value)
    with story.then(f"it is {text}"):
        assert written.value == text


def test_encode_writes_a_namedtuple_as_an_object_and_a_tuple_as_a_list(story):
    """A named tuple keeps its field names."""
    story.given("a named tuple with a tuple in it")
    Point = collections.namedtuple("Point", "x y")
    with story.when("it is written") as written:
        written.value = json.loads(bootstrap.encode({"at": Point(1, (2, 3))}))
    with story.then("it is an object with a list"):
        assert written.value == {"at": {"x": 1, "y": [2, 3]}}


@pytest.mark.parametrize("ascii_only, text", [(False, '"é"'), (True, '"\\u00e9"')], ids=["3.12-and-later", "3.11"])
def test_encode_escapes_non_ascii_text_only_on_python311(story, monkeypatch, ascii_only, text):
    """The runtimes differ in how they write é."""
    story.given("a runtime that writes ASCII only" if ascii_only else "a runtime that writes UTF-8")
    monkeypatch.setattr(bootstrap, "ASCII", ascii_only)
    with story.when("é is written") as written:
        written.value = bootstrap.encode("é")
    with story.then(f"it is {text}"):
        assert written.value == text


def test_encode_refuses_a_circular_value_but_not_a_repeated_one(story):
    """The same list twice is fine; a value inside itself is not."""
    story.given("a list used twice, and a dictionary that holds itself")
    shared = [1]
    loop: dict = {}
    loop["self"] = loop
    with story.then("the list is written twice"):
        assert bootstrap.encode({"a": shared, "b": shared}) == '{"a": [1], "b": [1]}'
    with story.when("the dictionary is written") as written:
        bootstrap.encode(loop)
    with story.then("it is a circular reference"):
        assert written.raised(ValueError, match="Circular reference detected")


def test_encode_refuses_what_json_cannot_hold(story):
    """A set is no JSON."""
    story.given("a dictionary with a set")
    with story.when("it is written") as written:
        bootstrap.encode({"when": {1, 2}})
    with story.then("it is a TypeError"):
        assert written.raised(TypeError, match="not JSON serializable")


# ---------------------------------------------------------------------------------------------------- context
def test_context_holds_the_functions_identity_and_the_time_left(story, capsys):
    """The context object has what a handler can ask it."""
    story.given("a context with 3 seconds left")
    context = bootstrap.LambdaContext(ENV, time.time() + 3)
    with story.then("it names function, version, memory, ARN, request and log"):
        assert (context.function_name, context.function_version, context.memory_limit_in_mb) == ("fn", "$LATEST", "128")
        assert (context.invoked_function_arn, context.aws_request_id) == (ENV["_SIM_INVOKED_ARN"], "req-1")
        assert (context.log_group_name, context.log_stream_name) == ("/aws/lambda/fn", "2026/01/01/[$LATEST]simulated")
        assert type(context).__module__ == "awslambdaric.lambda_context"
    with story.then("client context and identity are empty"):
        assert context.client_context is None and context.identity.cognito_identity_id is None
        assert context.identity.cognito_identity_pool_id is None
    with story.then("the time left counts down to 0, never below"):
        assert 0 < context.get_remaining_time_in_millis() <= 3000
        assert bootstrap.LambdaContext(ENV, time.time() - 1).get_remaining_time_in_millis() == 0
    with story.when("the handler logs a text and a number through it"):
        context.log("a line")
        context.log(7)
    with story.then("both are printed, without line breaks"):
        assert capsys.readouterr().out == "a line7"


def test_context_reads_the_client_context(story):
    """What a mobile app sends as client context reaches the handler."""
    story.given("a client context with custom values, an environment and a client")
    sent = {"custom": {"k": "v"}, "env": {"locale": "en"},
            "client": {"installation_id": "i", "app_title": "t", "app_version_name": "1.0", "app_version_code": "10",
                       "app_package_name": "p"}}

    def read(raw: bytes):
        env = {**ENV, "_SIM_CLIENT_CONTEXT": base64.b64encode(raw).decode()}
        return bootstrap.LambdaContext(env, time.time()).client_context

    with story.when("the context is made") as made:
        made.value = got = read(json.dumps(sent).encode())
    with story.then("all three are there"):
        assert (got.custom, got.env) == ({"k": "v"}, {"locale": "en"}) and vars(got.client) == sent["client"]
    with story.then("a client that is no object is left out"):
        got = read(b'{"client": "text"}')
        assert (got.custom, got.env, got.client) == (None, None, None)


# ----------------------------------------------------------------------------------------------------- mounts
def test_real_path_maps_what_is_under_a_mount(story, monkeypatch):
    """Paths of Lambda lead to local folders; every other path stays."""
    story.given("/var/task and /tmp mapped to local folders")
    monkeypatch.setattr(bootstrap, "MOUNTS", {"/var/task": "/local/code", "/tmp": "/local/tmp"})
    with story.then("the folder and what is in it are mapped, as text, bytes and Path"):
        assert bootstrap.real_path("/var/task") == "/local/code"
        assert bootstrap.real_path("/var/task/app/main.py") == "/local/code/app/main.py"
        assert bootstrap.real_path(b"/tmp/mark") == b"/local/tmp/mark"
        assert bootstrap.real_path(Path("/tmp/mark")) == "/local/tmp/mark"
    with story.then("a longer name, a folder that is not mapped and a file descriptor stay"):
        assert bootstrap.real_path("/tmpfile") == "/tmpfile"
        assert bootstrap.real_path("/opt/python") == "/opt/python"
        assert bootstrap.real_path(3) == 3


def test_real_path_keeps_a_path_already_in_a_local_folder(story, monkeypatch):
    """On Linux the local folders live under /tmp, itself a mount: their own paths must not be mapped once more."""
    story.given("local folders that are under /tmp")
    monkeypatch.setattr(bootstrap, "MOUNTS", {"/var/task": "/tmp/sim-code", "/tmp": "/tmp/sim-tmp"})
    with story.then("paths in them stay"):
        assert bootstrap.real_path("/tmp/sim-tmp") == "/tmp/sim-tmp"
        assert bootstrap.real_path("/tmp/sim-tmp/tmpab12") == "/tmp/sim-tmp/tmpab12"
        assert bootstrap.real_path(b"/tmp/sim-code/app.py") == b"/tmp/sim-code/app.py"
        assert bootstrap.real_path(Path("/tmp/sim-tmp/x")) == Path("/tmp/sim-tmp/x")
    with story.then("other paths under /tmp are mapped, also one whose name only starts the same"):
        assert bootstrap.real_path("/tmp/sim-tmpx") == "/tmp/sim-tmp/sim-tmpx"
        assert bootstrap.real_path("/tmp/mark") == "/tmp/sim-tmp/mark"


PATCHED_OS = ("stat", "lstat", "listdir", "scandir", "access", "readlink", "open", "remove", "unlink", "mkdir",
              "rmdir", "chmod", "utime", "truncate", "rename", "replace", "link", "symlink", "getcwd")

MOUNTED_MODULES = ("mounted_mod", "layer_mod", "pkg", "pkg.part")       # what the tests import from the mounts


@pytest.fixture()
def mounts(tmp_path, monkeypatch):
    """install_mounts() in this process, on local folders; everything it replaces is put back after the test."""
    local = {"/var/task": tmp_path / "task", "/opt": tmp_path / "opt", "/tmp": tmp_path / "tmp"}
    (local["/var/task"] / "pkg").mkdir(parents=True)
    (local["/var/task"] / "data.txt").write_text("from the code folder")
    (local["/var/task"] / "mounted_mod.py").write_text("import os\nHERE = __file__\n\n\ndef fail():\n"
                                                       "    raise ValueError(os.getcwd())\n")
    (local["/var/task"] / "pkg" / "__init__.py").write_text("")
    (local["/var/task"] / "pkg" / "part.py").write_text("VALUE = 5\n")
    (local["/opt"] / "python").mkdir(parents=True)
    (local["/opt"] / "python" / "layer_mod.py").write_text("NAME = 'layer'\n")
    local["/tmp"].mkdir()
    for name in PATCHED_OS:                                  # registers the originals: undo() puts them back
        monkeypatch.setattr(os, name, getattr(os, name))
    monkeypatch.setattr(builtins, "open", builtins.open)
    monkeypatch.setattr(io, "open", io.open)
    monkeypatch.setattr(tokenize, "open", tokenize.open)
    monkeypatch.setattr(tempfile, "tempdir", tempfile.tempdir)
    monkeypatch.setattr(sys, "path_hooks", list(sys.path_hooks))
    monkeypatch.setattr(sys, "path", ["/var/task", "/opt/python", *sys.path])
    monkeypatch.setattr(bootstrap, "MOUNTS", {k: str(v) for k, v in local.items()})
    try:
        bootstrap.install_mounts()
        yield local
    finally:
        monkeypatch.undo()
        sys.path_importer_cache.clear()
        for name in MOUNTED_MODULES:
            sys.modules.pop(name, None)


def test_mounted_files_are_read_from_the_local_folders(story, mounts):
    """A handler finds its files where Lambda has them."""
    story.given("a function's process with code, a layer and /tmp")
    with story.when("it reads /var/task/data.txt") as read:
        with open("/var/task/data.txt") as f:
            read.value = f.read()
    with story.then("it gets the file of the code folder"):
        assert read.value == "from the code folder"
    with story.then("folders are listed, files are found, and the working directory is /var/task"):
        assert os.listdir("/opt") == ["python"]
        assert os.path.isfile("/opt/python/layer_mod.py") and not os.path.exists("/opt/python/missing.py")
        assert os.getcwd() == "/var/task"
    with story.then("os.open works as well"):
        fd = os.open("/var/task/data.txt", os.O_RDONLY)
        try:
            assert os.read(fd, 4) == b"from"
        finally:
            os.close(fd)


def test_var_task_and_opt_are_read_only(story, mounts):
    """Code that writes beside itself works on a laptop and fails on Lambda; it fails here too."""
    story.given("a function's process")
    for what, attempt in (("writes a new file to /var/task", lambda: open("/var/task/new.txt", "w")),
                          ("appends to a file of the layer", lambda: open("/opt/python/layer_mod.py", mode="a")),
                          ("creates a file with os.open", lambda: os.open("/var/task/new.txt", os.O_WRONLY | os.O_CREAT)),
                          ("removes a file", lambda: os.remove("/var/task/data.txt")),
                          ("makes a folder in /opt", lambda: os.mkdir("/opt/more"))):
        with story.when(f"it {what}") as tried:
            attempt()
        with story.then("the file system is read-only"):
            assert tried.raised(OSError)
            assert tried.error.errno == errno.EROFS and tried.error.strerror == "Read-only file system"
    with story.then("the code folder is as it was"):
        assert sorted(p.name for p in mounts["/var/task"].iterdir()) == ["data.txt", "mounted_mod.py", "pkg"]


def test_tmp_is_the_environments_own_folder(story, mounts):
    """/tmp can be written, and is not the /tmp of the machine."""
    story.given("a function's process")
    with story.when("it writes a file to /tmp and moves it into a new folder"):
        with open("/tmp/mark", "w") as f:
            f.write("x")
        os.mkdir("/tmp/sub")
        os.rename("/tmp/mark", "/tmp/sub/moved")
    with story.then("the file is in the environment's own folder, which tempfile uses too"):
        assert (mounts["/tmp"] / "sub" / "moved").read_text() == "x"
        assert tempfile.gettempdir() == str(mounts["/tmp"])
    with story.when("it removes both"):
        os.remove("/tmp/sub/moved")
        os.rmdir("/tmp/sub")
    with story.then("the folder is empty"):
        assert list(mounts["/tmp"].iterdir()) == []


def test_modules_are_imported_under_their_lambda_paths(story, mounts):
    """__file__ and stack traces show the paths Lambda shows."""
    story.given("a module and a package in the code, and a module in the layer")
    with story.when("they are imported"):
        import layer_mod
        import mounted_mod
        import pkg.part
    with story.then("their files are under /var/task and /opt"):
        assert mounted_mod.HERE == "/var/task/mounted_mod.py" and layer_mod.__file__ == "/opt/python/layer_mod.py"
        assert (pkg.part.VALUE, pkg.__path__, pkg.part.__file__) == (5, ["/var/task/pkg"], "/var/task/pkg/part.py")
    with story.when("a function of the module raises") as call:
        mounted_mod.fail()
    with story.then("the trace has that path and the source line"):
        assert call.raised(ValueError, match="^/var/task$")
        assert bootstrap.user_frames(call.error.__traceback__, "/nowhere") == [
            '  File "/var/task/mounted_mod.py", line 6, in fail\n    raise ValueError(os.getcwd())\n']


# ------------------------------------------------------------------------------- loading the handler, the result
@pytest.fixture()
def code(tmp_path, monkeypatch):
    """A code folder on sys.path; the modules imported from it are forgotten afterwards."""
    root = os.path.realpath(tmp_path)
    monkeypatch.syspath_prepend(root)
    before = set(sys.modules)
    yield Path(root)
    for name in set(sys.modules) - before:
        sys.modules.pop(name, None)


def test_load_handler_gives_the_function(story, code):
    """module.function names the handler."""
    story.given("a module lb_ok with a function handler")
    (code / "lb_ok.py").write_text("def handler(event, context):\n    return 1\n")
    with story.when("lb_ok.handler is loaded") as loaded:
        loaded.value = func, error = bootstrap.load_handler("lb_ok.handler", str(code))
    with story.then("it is that function"):
        assert error is None and func.__name__ == "handler" and func.__module__ == "lb_ok"


def test_load_handler_answers_with_the_runtimes_init_errors(story, code):
    """Each way a handler cannot be loaded has the runtime's own error."""
    root = str(code)
    story.given("a module with a syntax error, one that raises, and one without a handler")
    (code / "lb_syntax.py").write_text("def handler(:\n")
    (code / "lb_raises.py").write_text("raise KeyError('boom')\n")
    (code / "lb_other.py").write_text("x = 1\n")
    with story.then("a name without a dot is malformed"):
        assert bootstrap.load_handler("nodot", root) == (None, {
            "errorMessage": "Bad handler 'nodot': not enough values to unpack (expected 2, got 1)",
            "errorType": "Runtime.MalformedHandlerName", "requestId": "", "stackTrace": []})
    with story.then("the syntax error is shown with its line"):
        _, error = bootstrap.load_handler("lb_syntax.handler", root)
        assert error["errorType"] == "Runtime.UserCodeSyntaxError"
        assert error["errorMessage"].startswith("Syntax error in module 'lb_syntax': ")
        assert error["stackTrace"] == ['  File "/var/task/lb_syntax.py" Line 1\n    def handler(:\n']
    with story.then("a missing module cannot be imported"):
        assert bootstrap.load_handler("lb_missing.handler", root) == (None, {
            "errorMessage": "Unable to import module 'lb_missing': No module named 'lb_missing'",
            "errorType": "Runtime.ImportModuleError", "requestId": "", "stackTrace": []})
    with story.then("what the module raises is shown with the frames of the import"):
        _, error = bootstrap.load_handler("lb_raises.handler", root)
        assert (error["errorMessage"], error["errorType"]) == ("'boom'", "KeyError")
        assert error["stackTrace"] == bootstrap.IMPORT_FRAMES + [
            '  File "/var/task/lb_raises.py", line 1, in <module>\n    raise KeyError(\'boom\')\n']
        assert bootstrap.load_handler(".handler", root)[1]["stackTrace"] == bootstrap.EMPTY_FRAMES
    with story.then("a module without the function says so"):
        assert bootstrap.load_handler("lb_other.handler", root) == (None, {
            "errorMessage": "Handler 'handler' missing on module 'lb_other'", "errorType": "Runtime.HandlerNotFound",
            "requestId": "", "stackTrace": []})


@pytest.mark.parametrize("raw,message", [
    (b"{", "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"),
    (b'{}\n[1,\n 2]', "Extra data: line 2 column 1 - line 3 column 4 (char 3 - 10)")], ids=["open", "two-values"])
def test_unmarshal_message_names_what_is_wrong_with_the_event(story, raw, message):
    """An event that Python cannot read is refused with the runtime's words."""
    story.given(f"the event {raw!r}")
    with story.when("Python reads it") as read:
        json.loads(raw)
    with story.then(f"the message is {message!r}"):
        assert read.raised(ValueError) and bootstrap.unmarshal_message(raw, read.error) == message


def test_send_result_sends_json_bytes_or_a_marshal_error(story):
    """A result is JSON, or bytes as they are, or an error when it is neither."""
    story.given("results that are a dictionary, bytes and a set")
    sent = []
    with story.when("they are sent"):
        for result in ({"a": Decimal("1.50")}, b"\x00\x01", {1, 2}):
            bootstrap.send_result(result, "req-1", lambda kind, value: sent.append((kind, value)))
    with story.then("the first two arrive, as JSON and as base64"):
        assert sent[:2] == [("ok", '{"a": 1.50}'), ("bytes", "AAE=")]
    with story.then("the set is a marshal error"):
        assert sent[2] == ("error", {"errorMessage": "Unable to marshal response: Object of type set is not JSON "
                                                     "serializable", "errorType": "Runtime.MarshalError",
                                     "requestId": "req-1", "stackTrace": []})


def test_send_result_reports_a_result_file_that_cannot_be_written(story):
    """A full disk is an error of the invocation, not a silent end."""
    story.given("a result that cannot be written")
    sent = []

    def finish(kind, value):
        if kind == "ok":
            raise ValueError("no room")
        sent.append((kind, value))
    with story.when("it is sent"):
        bootstrap.send_result([1], "req-2", finish)
    with story.then("a marshal error is sent instead"):
        assert sent == [("error", bootstrap.marshal_error(ValueError("no room"), "req-2"))]


def test_enter_environment_makes_the_process_look_like_lambda(story, tmp_path, monkeypatch):
    """Folders, import path and C library are those of Lambda, and the simulator's own variables are hidden."""
    story.given("a process with the simulator's variables for python3.13 and a layer")
    opt = tmp_path / "opt"
    (opt / "python").mkdir(parents=True)
    saved = dict(os.environ)
    monkeypatch.setattr(bootstrap, "MOUNTS", {})
    monkeypatch.setattr(bootstrap, "install_mounts", lambda: None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(platform, "libc_ver", platform.libc_ver)
    monkeypatch.chdir(tmp_path)
    try:
        os.environ.update(_SIM_OPT=str(opt), _SIM_TMP=str(tmp_path / "tmp"), AWS_EXECUTION_ENV="AWS_Lambda_python3.13")
        with story.when("it enters the environment") as entered:
            entered.value = env = bootstrap.enter_environment(str(tmp_path))
        with story.then("the variables are returned and not visible to the handler"):
            assert env["_SIM_OPT"] == str(opt) and "_SIM_OPT" not in os.environ and "_SIM_TMP" not in os.environ
        with story.then("code, layer and /tmp are mapped, and the working directory is the code"):
            assert bootstrap.MOUNTS == {"/var/task": str(tmp_path), "/opt": str(opt), "/tmp": str(tmp_path / "tmp")}
            assert os.getcwd() == str(tmp_path)
        with story.then("modules are looked up in Lambda's order"):
            site = "/opt/python/lib/python3.13/site-packages"
            assert sys.path[:3] == ["/var/task", site, "/opt/python"] and sys.path[-1] == site
        with story.then("the C library is glibc"):
            assert platform.libc_ver()[0] == "glibc"
    finally:
        os.environ.clear()
        os.environ.update(saved)
