"""The parts of the child-process bootstrap, called in this process: the traceback as the runtime prints it, the
result as the runtime writes it, the context object, and the /var/task, /opt and /tmp mounts."""
import base64
import builtins
import collections
import errno
import io
import json
import os
import sys
import tempfile
import time
import tokenize
from decimal import Decimal
from pathlib import Path

import pytest

from lambda_simulator import bootstrap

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
def test_user_frames_shows_only_the_functions_files_under_var_task(tmp_path):
    root = os.path.realpath(tmp_path)
    source = "def inner():\n    raise ValueError('no')\n\n\ndef handler():\n    return inner()\n"
    Path(root, "handler.py").write_text(source)
    frames = bootstrap.user_frames(raised(root + "/handler.py", source), root)
    assert frames == ['  File "/var/task/handler.py", line 6, in handler\n    return inner()\n',
                      '  File "/var/task/handler.py", line 2, in inner\n    raise ValueError(\'no\')\n']


def test_user_frames_keeps_var_task_paths_and_drops_everything_else(tmp_path):
    outside = raised(str(tmp_path / "elsewhere.py"), "def handler():\n    raise KeyError('k')\n")
    assert bootstrap.user_frames(outside, "/nowhere") == []
    inside = raised("/var/task/app.py", "def handler():\n    raise KeyError('k')\n")
    assert bootstrap.user_frames(inside, "/nowhere") == ['  File "/var/task/app.py", line 2, in handler\n']


@pytest.mark.parametrize("depth,count", [(5, "  [Previous line repeated 1 more time]\n"),
                                         (10, "  [Previous line repeated 6 more times]\n")])
def test_user_frames_counts_a_recursion_as_python_does(tmp_path, depth, count):
    root = os.path.realpath(tmp_path)
    source = "def handler(n):\n    if n == 1:\n        raise RuntimeError('deep')\n    return handler(n - 1)\n"
    Path(root, "handler.py").write_text(source)
    frames = bootstrap.user_frames(raised(root + "/handler.py", source, f"handler({depth})"), root)
    again = '  File "/var/task/handler.py", line 4, in handler\n    return handler(n - 1)\n'
    assert frames == [again] * 3 + [count, '  File "/var/task/handler.py", line 3, in handler\n'
                                           "    raise RuntimeError('deep')\n"]


def test_user_frames_shows_a_layers_file_under_opt(tmp_path, monkeypatch):
    layer = tmp_path / "layer"
    (layer / "python").mkdir(parents=True)
    source = "def handler():\n    raise OSError('layer')\n"
    (layer / "python" / "lib.py").write_text(source)
    monkeypatch.setitem(bootstrap.MOUNTS, "/opt", str(layer))
    local = raised(os.path.realpath(layer) + "/python/lib.py", source)       # the layer's local file
    mounted = raised("/opt/python/lib.py", source)                            # the same file, seen through /opt
    missing = raised("/opt/python/other.py", source)                          # no such file in the layer
    assert bootstrap.user_frames(local, "/nowhere") == ['  File "/opt/python/lib.py", line 2, in handler\n'
                                                        "    raise OSError('layer')\n"]
    assert bootstrap.user_frames(mounted, "/nowhere") == ['  File "/opt/python/lib.py", line 2, in handler\n']
    assert bootstrap.user_frames(missing, "/nowhere") == []


# ----------------------------------------------------------------------------------------------------- encode
def test_encode_writes_a_decimal_with_its_digits():
    assert bootstrap.encode({"price": Decimal("1.10"), "big": Decimal("12345678901234567890.5")}) == \
        '{"price": 1.10, "big": 12345678901234567890.5}'
    assert bootstrap.encode([Decimal("0E-8"), "text", None]) == '[0E-8, "text", null]'


def test_encode_writes_a_namedtuple_as_an_object_and_a_tuple_as_a_list():
    Point = collections.namedtuple("Point", "x y")
    assert json.loads(bootstrap.encode({"at": Point(1, (2, 3))})) == {"at": {"x": 1, "y": [2, 3]}}


def test_encode_writes_nan_and_infinity_as_bare_words():
    assert bootstrap.encode([float("nan"), float("inf"), float("-inf")]) == "[NaN, Infinity, -Infinity]"


def test_encode_escapes_non_ascii_text_only_on_python311(monkeypatch):
    monkeypatch.setattr(bootstrap, "ASCII", False)
    assert bootstrap.encode("é") == '"é"'
    monkeypatch.setattr(bootstrap, "ASCII", True)
    assert bootstrap.encode("é") == '"\\u00e9"'


def test_encode_refuses_a_circular_value_but_not_a_repeated_one():
    shared = [1]
    assert bootstrap.encode({"a": shared, "b": shared}) == '{"a": [1], "b": [1]}'
    loop: dict = {}
    loop["self"] = loop
    with pytest.raises(ValueError, match="Circular reference detected"):
        bootstrap.encode(loop)


def test_encode_refuses_what_json_cannot_hold():
    with pytest.raises(TypeError, match="not JSON serializable"):
        bootstrap.encode({"when": {1, 2}})


# ---------------------------------------------------------------------------------------------------- context
def test_context_holds_the_functions_identity_and_the_time_left(capsys):
    context = bootstrap.LambdaContext(ENV, time.time() + 3)
    assert (context.function_name, context.function_version, context.memory_limit_in_mb) == ("fn", "$LATEST", "128")
    assert (context.invoked_function_arn, context.aws_request_id) == (ENV["_SIM_INVOKED_ARN"], "req-1")
    assert (context.log_group_name, context.log_stream_name) == ("/aws/lambda/fn", "2026/01/01/[$LATEST]simulated")
    assert context.client_context is None and context.identity.cognito_identity_id is None
    assert context.identity.cognito_identity_pool_id is None
    assert 0 < context.get_remaining_time_in_millis() <= 3000
    assert bootstrap.LambdaContext(ENV, time.time() - 1).get_remaining_time_in_millis() == 0
    assert type(context).__module__ == "awslambdaric.lambda_context"
    context.log("a line")
    context.log(7)
    assert capsys.readouterr().out == "a line7"


def test_context_reads_the_client_context():
    sent = {"custom": {"k": "v"}, "env": {"locale": "en"},
            "client": {"installation_id": "i", "app_title": "t", "app_version_name": "1.0", "app_version_code": "10",
                       "app_package_name": "p"}}
    env = {**ENV, "_SIM_CLIENT_CONTEXT": base64.b64encode(json.dumps(sent).encode()).decode()}
    got = bootstrap.LambdaContext(env, time.time()).client_context
    assert (got.custom, got.env) == ({"k": "v"}, {"locale": "en"})
    assert vars(got.client) == sent["client"]
    env["_SIM_CLIENT_CONTEXT"] = base64.b64encode(b'{"client": "text"}').decode()
    got = bootstrap.LambdaContext(env, time.time()).client_context
    assert (got.custom, got.env, got.client) == (None, None, None)


# ----------------------------------------------------------------------------------------------------- mounts
def test_real_path_maps_what_is_under_a_mount(monkeypatch):
    monkeypatch.setattr(bootstrap, "MOUNTS", {"/var/task": "/local/code", "/tmp": "/local/tmp"})
    assert bootstrap.real_path("/var/task") == "/local/code"
    assert bootstrap.real_path("/var/task/app/main.py") == "/local/code/app/main.py"
    assert bootstrap.real_path(b"/tmp/mark") == b"/local/tmp/mark"
    assert bootstrap.real_path(Path("/tmp/mark")) == "/local/tmp/mark"
    assert bootstrap.real_path("/tmpfile") == "/tmpfile"          # only whole path parts count
    assert bootstrap.real_path("/opt/python") == "/opt/python"    # no layer: /opt is not mounted
    assert bootstrap.real_path(3) == 3                            # a file descriptor is not a path


def test_real_path_keeps_a_path_already_in_a_local_folder(monkeypatch):
    # on Linux the local folders live under /tmp, itself a mount: their own paths must not be mapped once more
    monkeypatch.setattr(bootstrap, "MOUNTS", {"/var/task": "/tmp/sim-code", "/tmp": "/tmp/sim-tmp"})
    assert bootstrap.real_path("/tmp/sim-tmp") == "/tmp/sim-tmp"
    assert bootstrap.real_path("/tmp/sim-tmp/tmpab12") == "/tmp/sim-tmp/tmpab12"
    assert bootstrap.real_path(b"/tmp/sim-code/app.py") == b"/tmp/sim-code/app.py"
    assert bootstrap.real_path(Path("/tmp/sim-tmp/x")) == Path("/tmp/sim-tmp/x")
    assert bootstrap.real_path("/tmp/sim-tmpx") == "/tmp/sim-tmp/sim-tmpx"   # only whole path parts count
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


def test_mounted_files_are_read_from_the_local_folders(mounts):
    with open("/var/task/data.txt") as f:
        assert f.read() == "from the code folder"
    assert os.listdir("/opt") == ["python"]
    assert os.path.isfile("/opt/python/layer_mod.py") and not os.path.exists("/opt/python/missing.py")
    assert os.getcwd() == "/var/task"
    fd = os.open("/var/task/data.txt", os.O_RDONLY)
    try:
        assert os.read(fd, 4) == b"from"
    finally:
        os.close(fd)


def test_var_task_and_opt_are_read_only(mounts):
    for attempt in (lambda: open("/var/task/new.txt", "w"), lambda: open("/opt/python/layer_mod.py", mode="a"),
                    lambda: os.open("/var/task/new.txt", os.O_WRONLY | os.O_CREAT),
                    lambda: os.remove("/var/task/data.txt"), lambda: os.mkdir("/opt/more")):
        with pytest.raises(OSError) as caught:
            attempt()
        assert caught.value.errno == errno.EROFS and caught.value.strerror == "Read-only file system"
    assert sorted(p.name for p in mounts["/var/task"].iterdir()) == ["data.txt", "mounted_mod.py", "pkg"]


def test_tmp_is_the_environments_own_folder(mounts):
    with open("/tmp/mark", "w") as f:
        f.write("x")
    os.mkdir("/tmp/sub")
    os.rename("/tmp/mark", "/tmp/sub/moved")
    assert (mounts["/tmp"] / "sub" / "moved").read_text() == "x"
    assert tempfile.gettempdir() == str(mounts["/tmp"])
    os.remove("/tmp/sub/moved")
    os.rmdir("/tmp/sub")
    assert list(mounts["/tmp"].iterdir()) == []


def test_modules_are_imported_under_their_lambda_paths(mounts):
    import layer_mod
    import mounted_mod
    import pkg.part
    assert mounted_mod.HERE == "/var/task/mounted_mod.py" and layer_mod.__file__ == "/opt/python/layer_mod.py"
    assert (pkg.part.VALUE, pkg.__path__, pkg.part.__file__) == (5, ["/var/task/pkg"], "/var/task/pkg/part.py")
    with pytest.raises(ValueError) as caught:
        mounted_mod.fail()
    assert bootstrap.user_frames(caught.value.__traceback__, "/nowhere") == [
        '  File "/var/task/mounted_mod.py", line 6, in fail\n    raise ValueError(os.getcwd())\n']
    assert str(caught.value) == "/var/task"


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


def test_load_handler_gives_the_function(code):
    (code / "lb_ok.py").write_text("def handler(event, context):\n    return 1\n")
    func, error = bootstrap.load_handler("lb_ok.handler", str(code))
    assert error is None and func.__name__ == "handler" and func.__module__ == "lb_ok"


def test_load_handler_answers_with_the_runtimes_init_errors(code):
    root = str(code)
    (code / "lb_syntax.py").write_text("def handler(:\n")
    (code / "lb_raises.py").write_text("raise KeyError('boom')\n")
    (code / "lb_other.py").write_text("x = 1\n")
    assert bootstrap.load_handler("nodot", root) == (None, {
        "errorMessage": "Bad handler 'nodot': not enough values to unpack (expected 2, got 1)",
        "errorType": "Runtime.MalformedHandlerName", "requestId": "", "stackTrace": []})
    _, error = bootstrap.load_handler("lb_syntax.handler", root)
    assert error["errorType"] == "Runtime.UserCodeSyntaxError"
    assert error["errorMessage"].startswith("Syntax error in module 'lb_syntax': ")
    assert error["stackTrace"] == ['  File "/var/task/lb_syntax.py" Line 1\n    def handler(:\n']
    assert bootstrap.load_handler("lb_missing.handler", root) == (None, {
        "errorMessage": "Unable to import module 'lb_missing': No module named 'lb_missing'",
        "errorType": "Runtime.ImportModuleError", "requestId": "", "stackTrace": []})
    _, error = bootstrap.load_handler("lb_raises.handler", root)
    assert (error["errorMessage"], error["errorType"]) == ("'boom'", "KeyError")
    assert error["stackTrace"] == bootstrap.IMPORT_FRAMES + [
        '  File "/var/task/lb_raises.py", line 1, in <module>\n    raise KeyError(\'boom\')\n']
    assert bootstrap.load_handler(".handler", root)[1]["stackTrace"] == bootstrap.EMPTY_FRAMES
    assert bootstrap.load_handler("lb_other.handler", root) == (None, {
        "errorMessage": "Handler 'handler' missing on module 'lb_other'", "errorType": "Runtime.HandlerNotFound",
        "requestId": "", "stackTrace": []})


@pytest.mark.parametrize("raw,message", [
    (b"{", "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)"),
    (b'{}\n[1,\n 2]', "Extra data: line 2 column 1 - line 3 column 4 (char 3 - 10)")])
def test_unmarshal_message_names_what_is_wrong_with_the_event(raw, message):
    with pytest.raises(ValueError) as caught:
        json.loads(raw)
    assert bootstrap.unmarshal_message(raw, caught.value) == message


def test_send_result_sends_json_bytes_or_a_marshal_error():
    sent = []
    finish = lambda kind, value: sent.append((kind, value))
    bootstrap.send_result({"a": Decimal("1.50")}, "req-1", finish)
    bootstrap.send_result(b"\x00\x01", "req-1", finish)
    bootstrap.send_result({1, 2}, "req-1", finish)
    assert sent[:2] == [("ok", '{"a": 1.50}'), ("bytes", "AAE=")]
    assert sent[2] == ("error", {"errorMessage": "Unable to marshal response: Object of type set is not JSON "
                                                 "serializable", "errorType": "Runtime.MarshalError",
                                 "requestId": "req-1", "stackTrace": []})


def test_send_result_reports_a_result_file_that_cannot_be_written():
    sent = []

    def finish(kind, value):
        if kind == "ok":
            raise ValueError("no room")
        sent.append((kind, value))
    bootstrap.send_result([1], "req-2", finish)
    assert sent == [("error", bootstrap.marshal_error(ValueError("no room"), "req-2"))]


def test_enter_environment_makes_the_process_look_like_lambda(tmp_path, monkeypatch):
    import platform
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
        env = bootstrap.enter_environment(str(tmp_path))
        assert env["_SIM_OPT"] == str(opt) and "_SIM_OPT" not in os.environ and "_SIM_TMP" not in os.environ
        assert bootstrap.MOUNTS == {"/var/task": str(tmp_path), "/opt": str(opt), "/tmp": str(tmp_path / "tmp")}
        assert os.getcwd() == str(tmp_path)
        site = "/opt/python/lib/python3.13/site-packages"
        assert sys.path[:3] == ["/var/task", site, "/opt/python"] and sys.path[-1] == site
        assert platform.libc_ver()[0] == "glibc"
    finally:
        os.environ.clear()
        os.environ.update(saved)
