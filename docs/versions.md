# Python runtimes

`Simulator(version=...)` picks the runtime a function gets when `CreateFunction` names none, and each function runs
as its own `Runtime` says: `python3.11`, `python3.12` (the default) or `python3.13`. Any other version is refused
with `ValueError`.

```python
from lambda_simulator import Simulator

with Simulator(version="3.13"):
    ...  # functions created with Runtime="python3.11" still behave like python3.11
```

A function runs on a local Python of its runtime when one is installed (pyenv, uv, Homebrew or the PATH); otherwise
on the Python that runs the simulator. What the runtime itself shows (stack frames, the path of its standard library,
escaping, `AWS_EXECUTION_ENV`) follows the function's runtime either way.

Every rule below was recorded on real AWS Lambda with each runtime: the same scenario files were run three times,
once per runtime, and a call is listed only when the answers differed. The recordings are in
`tests/fixtures/real@3.11`, `real@3.12` and `real@3.13`.

## What differs between the runtimes

| Area | python3.11 | python3.12 | python3.13 |
|---|---|---|---|
| Non-ASCII text in a result or an error | escaped (`\u00e9`) | as it is (UTF-8) | as it is (UTF-8) |
| Frames above an import-time error | `importlib/__init__.py` line 126, then 6 frozen frames of 3.11 | line 90, frames of 3.12 | line 88, frames of 3.13 |
| A handler with an empty module name (`.handler`) | `_sanity_check` at line 1114 | line 1298 | line 1301 |
| Paths in tracebacks and import errors | `/var/lang/lib/python3.11/...` | `/var/lang/lib/python3.12/...` | `/var/lang/lib/python3.13/...` |
| `AWS_EXECUTION_ENV` | `AWS_Lambda_python3.11` | `AWS_Lambda_python3.12` | `AWS_Lambda_python3.13` |
| `platform.libc_ver()` | `glibc 2.26` (Amazon Linux 2) | `glibc 2.34` (Amazon Linux 2023) | `glibc 2.34` |
| Standard library | that Python's | that Python's | that Python's (no `cgi`, `imghdr`, ...) |

Not differences: the API answers (`CreateFunction`, `GetFunction`, layers, aliases) are the same apart from the runtime
name. Real Lambda returns some lists (`ListAliases`, `ListFunctionUrlConfigs`, `ListFunctionEventInvokeConfigs`) in an
order that changes from run to run, which no simulator can match.

## How close each runtime is

Each file was scored once on every runtime before the fixes it led to (the lab's `first_runs/lambda.json`).

| File | 3.11 first / now | 3.12 first / now | 3.13 first / now |
|---|---|---|---|
| base (14) | 2 / 14 | 14 / 14 | 14 / 14 |
| features_0_2 (5) | 1 / 3 | 5 / 5 | 4 / 4 |
| fixes_0_2 (3) | 2 / 3 | 3 / 3 | 3 / 3 |
| gemini_r1a (40) | 3 / 40 | 40 / 40 | 38 / 40 |
| gemini_r1b (40) | 16 / 34 | 34 / 34 | 35 / 35 |
| gemini_r2a (19) | 3 / 19 | 19 / 19 | 19 / 19 |
| gemini_r2b (30) | 24 / 29 | 26 / 26 | 28 / 28 |
| holdout_a (40) | 14 / 39 | 39 / 39 | 36 / 39 |
| holdout_b (47) | 14 / 42 | 41 / 41 | 41 / 44 |
| more_0_2 (2) | 0 / 2 | 2 / 2 | 2 / 2 |
| p4_lam_r1a (40) | 31 / 35 | 30 / 36 | 31 / 36 |
| p4_lam_r1b (39) | 35 / 38 | 35 / 38 | 34 / 37 |

## Held-out file

39 scenarios no fix had seen, recorded with each runtime and scored once with the engine frozen (86b1f2a):

| Runtime | Scenarios that agree | Calls with the same outcome | Same values |
|---|---|---|---|
| python3.11 | 32 of 39 | 100.0% | 95.2% |
| python3.12 | 31 of 39 | 100.0% | 94.8% |
| python3.13 | 33 of 39 | 100.0% | 95.7% |

The misses are listed in [limits](limits.md).
