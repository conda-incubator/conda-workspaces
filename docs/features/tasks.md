# Tasks

Tasks are named shell commands that can live alongside workspace
environment definitions or in a tasks-only manifest. Run them with
`conda task run`.

## Task commands

![task quickstart demo](../../demos/task-quickstart.gif)

A task's string `cmd` runs through the shell. A list of strings supplies the
executable and its arguments separately:

```toml
[tasks]
build = "python -m build"
build-alt = { cmd = ["python", "-m", "build", "--wheel"] }
```

## Task dependencies

![depends-on demo](../../demos/depends-on.gif)

Tasks can depend on other tasks. Dependencies run in the order you list
them, each one right after its own dependencies:

```toml
[tasks]
compile = { cmd = "gcc -o main main.c", description = "Compile the program" }
test = { cmd = "./main --test", depends-on = ["compile"], description = "Run tests" }

[tasks.check]
depends-on = ["test", "lint"]
description = "Run all checks"
```

Running `conda task run check` resolves the full dependency graph and
runs each task in order.

If a task fails, the remaining tasks don't run, and `conda task run`
exits with the exit code of the failed task. On Linux and macOS, a task ended by a
signal gives 128 plus the signal number, such as 143 for `SIGTERM`. Ctrl+C also
stops conda itself, which then exits with 1.

## Task aliases

Tasks with no `cmd` that only list dependencies act as aliases:

```toml
[tasks.check]
depends-on = ["test", "lint", "typecheck"]
description = "Run all checks"
```

## Hidden tasks

Tasks prefixed with `_` are hidden from `conda task list` but can still
be referenced as dependencies or run explicitly:

```toml
[tasks]
_setup = "mkdir -p build/"

[tasks.build]
cmd = "make"
depends-on = ["_setup"]
```

## Task arguments

![templates demo](../../demos/templates.gif)

Tasks can accept named arguments with optional defaults:

```toml
[tasks.test]
cmd = ["pytest", "{{ test_path }}", "-v"]
args = [
  { arg = "test_path", default = "tests/" },
]
description = "Run tests on a path"
```

Run with:

```bash
conda task run test src/tests/
```

Use list-form commands when referencing named arguments. Each rendered list
item stays one argument, including spaces and shell metacharacters. String
commands reject named-argument references, including filters and conditionals,
because quoting a value before inserting it into shell source is unsafe.

To migrate `cmd = "pytest {{ test_path }} -v"`, use the list form above.
A shell task can put a named argument in its `env` table and have the program
read that environment variable directly. Do not interpolate untrusted values
into an interpreter's code argument, such as `sh -c` or `python -c`.

## Template variables

Commands support Jinja2 templates with `conda.*` context variables:

| Variable | Description |
|---|---|
| `{{ conda.platform }}` | Current platform (e.g. `osx-arm64`) |
| `{{ conda.environment_name }}` | Selected environment name, or the active environment when none is selected |
| `{{ conda.environment.name }}` | Alias for `conda.environment_name` |
| `{{ conda.prefix }}` | Target conda environment prefix path |
| `{{ conda.version }}` | conda version |
| `{{ conda.manifest_path }}` | Path to the task file |
| `{{ conda.init_cwd }}` | Current working directory at rendering time |
| `{{ conda.is_win }}` | `True` on Windows |
| `{{ conda.is_unix }}` | `True` on non-Windows |
| `{{ conda.is_linux }}` | `True` on Linux |
| `{{ conda.is_osx }}` | `True` on macOS |

When reading from `pixi.toml`, `{{ pixi.platform }}` etc. also work as
aliases.

## Task environment variables

```toml
[tasks.test]
cmd = "pytest"
env = { PYTHONPATH = "src", DATABASE_URL = "sqlite:///test.db" }
```

## Clean environment

Run a task with only essential environment variables:

```toml
[tasks]
isolated-test = { cmd = "pytest", clean-env = true }
```

Or via CLI: `conda task run test --clean-env`

## Task caching

![caching demo](../../demos/caching.gif)

When `inputs` and `outputs` are specified, tasks are cached and
re-execution is skipped when inputs haven't changed:

```toml
[tasks.build]
cmd = "python -m build"
inputs = ["src/**/*.py", "pyproject.toml"]
outputs = ["dist/*.whl"]
```

:::{tip}
The cache compares SHA-256 fingerprints for declared inputs and outputs,
favoring correctness over timestamp shortcuts.
:::

## Platform-specific tasks

![platform overrides demo](../../demos/platform-overrides.gif)

Define a task differently on one platform with a `target` table:

::::{tab-set}

:::{tab-item} TOML

```toml
[tasks]
clean = "rm -rf build/"

[target.win-64.tasks]
clean = "rd /s /q build"
```

:::

:::{tab-item} Jinja2 conditional

```toml
[tasks]
clean = "{% if conda.is_win %}rd /s /q build{% else %}rm -rf build/{% endif %}"
```

:::

::::

A task under `[target.<platform>.tasks]` replaces the whole task on that
platform, as in pixi. Repeat the dependencies, environment variables and other
fields you want to keep.

Besides a platform such as `win-64`, a target can be a family (`linux`, `osx`,
`win`, or `unix` for Linux and macOS) or a pattern such as `"linux-*"`. If
several tables match, the last one in the file wins, so put `[target.unix.tasks]`
before `[target.osx-arm64.tasks]`.

A task that is only defined in target tables can't run on other platforms, and
`conda task list` leaves it out there.

To change single fields and keep the rest, add `target` to the task itself.
pixi doesn't accept this form:

```toml
[tasks.build]
cmd = "make"
depends-on = ["clean"]

[tasks.build.target.win-64]
cmd = "nmake"
```

## Task environment targeting

:::{versionchanged} 0.4.0
When a task is defined in a manifest that also declares workspace
environments, `conda task run` uses the workspace's `default` environment
if it is installed. Otherwise, it uses the current shell environment,
as it does for tasks without a workspace. `-e <env>` and a task's
`default-environment` key take precedence.
:::

Select a workspace environment explicitly with `-e <env>`:

```bash
conda task run test -e myenv
```

Tasks can also declare a default environment:

```toml
[tasks.test-legacy]
cmd = "pytest"
default-environment = "py38-compat"
```

## User-level tasks

Define tasks in `~/.config/conda/tasks.toml` to make them available in
any directory without repeating definitions:

```toml
[tasks]
fmt = { cmd = "ruff format .", description = "Format Python files" }
clean = { cmd = "git clean -fdx -e .conda", description = "Remove untracked files" }
check = { cmd = "ruff check --fix .", description = "Lint and auto-fix" }
```

User tasks act as defaults. If a local manifest defines a task with the
same name, the manifest task takes precedence. `conda task list` marks
user-sourced tasks with `(user)` so you can tell where each task comes
from:

```console
$ conda task list
  build    python -m build
  test     pytest tests/ -v
  fmt      ruff format .        (user)
  clean    git clean -fdx ...   (user)
```

User tasks work even outside a workspace. See
{ref}`User-level tasks <user-level-tasks>` for file location details and merge
semantics.
