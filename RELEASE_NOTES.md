# Release Notes

Release notes for the **stardag SDK** (`pip install stardag`). These cover significant changes and migration guides for SDK versions published to PyPI.

For changes to the Registry API, UI, and other components, see [CHANGELOG.md](CHANGELOG.md).

---

## v0.32.0 — Completed task references and external tasks

Released 2026-12-22 together with the registry server `server-v0.11.0`.
Registering a completed task reference needs that server; everything else
works against an older one. Upgrade the registry first if you will use
references.

### Upgrading

- **No code changes.** Nothing is renamed or removed. `sd.AliasTask` stays
  deprecated; its deprecation now points at completed task references for
  a referenced class that is gone.
- **Server first, if you use references.** A build holding a completed task
  reference fails against a registry older than `server-v0.11.0` with
  `sd.ReferencesUnsupportedError`, before anything runs; so does a build
  created with `allow_reference_completion=True`. Builds without references
  send nothing new and work against an older registry as before. External
  tasks register like any task and need nothing new.
- **Self-hosted deployments** upgrade with `stardag self-host upgrade`,
  which now defaults to `0.11.0`. The migration adds three boolean columns
  (catalog-only). Finish the rollout before any build registers a
  reference, and do not roll the image back once one has.
- **A `.stardag/config.toml` directly in a home directory is never a project
  config.** See [Configuration](#configuration) below: a deployment that
  overrides `HOME` and keeps its project config in the service user's own
  home must move it.

### Completed task references: depending on a task whose class is gone

`MyTask.ref(...)` and the committed task store rebuild the real task, so
they need its class. When that class is gone, or was changed so it no longer
validates the stored body, but its outputs are still there, subclass
`sd.CompletedTaskReferenceABC`:

```python
from stardag.target.serialize import get_serializer


class ScoresOutput(sd.CompletedTaskReferenceABC, sd.LoadableTask[list[int]]):
    """The output of the removed ``Scores`` task, by URI."""

    uri: str

    def complete(self) -> bool:
        return sd.get_file_target(self.uri).exists()

    def load(self) -> list[int]:
        return get_serializer(list[int]).load(sd.get_file_target(self.uri))


scores = ScoresOutput(task_id=OLD_ID, uri=OLD_URI)
report = Report(scores=scores)  # same id as with the removed task
sd.build(report)
```

- **Same downstream ids.** Its id is `task_id`, and a parent hashes it as it
  hashed the real task. `description` and any field you add are kept in the
  instance body and change no id.
- **Never run.** It has no upstreams, and `run()` raises
  `sd.TaskNotRunnableError`. A build checks every reference its discovery
  reaches before registering or running anything, and fails with
  `sd.ReferenceIncompleteError`, naming each incomplete one. Discovery stops
  at a complete task, so a reference behind one is not checked (the build
  does not need it); `register_all=True` walks through complete tasks. As a
  build root it is only checked.
- **Static only.** Declare it in a `requires()` or pass it as a root. A
  `run()` that yields one fails with `sd.ReferenceYieldedError` (also a
  `TypeError`). One reached through the closure of a yielded task is refused
  too, unless the same reference is a registered member of the build's
  static plan; a Modal worker or a process-pool subprocess does not know the
  static plan and refuses every such reference. For a dynamic dependency,
  yield `MyTask.ref(...)` or an external task.
- **One construction per task id.** A reference and the real task, or two
  references to one id, in one build raise `sd.InstanceConflictError`.
- **An ordinary task class**, rehydrated by workers from its body, with no
  pickled types (unlike `AliasTask`). Also subclass `sd.LoadableTask[T]` to
  make it fit `sd.TaskLoads[T]`.

**A reference never overrules a real class.** The registry accepts the
reference's own check as the task's completion only while no real task
class has registered that task in this registry (it was built elsewhere,
or never registered here). If one has, and the registry does not hold the task
completed (it was invalidated, say), the build fails right after
registration, before any work, with `sd.ReferenceBlockedError`. Build the
real task, or pass `allow_reference_completion=True` to accept the
reference's check for that build. The flag is on `sd.build` / `build_aio`,
the sequential builds, `sd.register`, the Prefect builds and
`StardagApp.build_trigger`. A resumed build keeps the value it was created
with; passing `True` for a build created without it raises `ValueError`.

`sd.register` refuses a reference among its tasks (a reference has no handle
to return); register the tasks that depend on it. A `TaskRef` pinned to an
instance a reference registered is refused at hydration, and unpinned
instance choices (`from_registry`, unpinned `Task.ref`, `stardag tasks ref`,
`stardag tasks check`) skip such instances. `stardag tasks show` marks them.

### External tasks: assets Stardag never builds

`sd.CompletedExternalTaskABC` makes an asset another system produces (a
table, files a vendor delivers) an ordinary task whose parameters identify
it and give its id:

```python
class ClosingPrice(sd.CompletedExternalTaskABC, sd.LoadableTask[float]):
    day: str

    def _complete(self) -> bool:
        return price_exists(self.day)

    def load(self) -> float:
        return read_price(self.day)
```

It is never run (`sd.TaskNotRunnableError`). Its `complete()` is final and
raises `sd.ExternalTaskIncompleteError` when the asset is missing, so a
build fails at discovery, before anything depending on it runs; one yielded
from a `run()` fails the yielding task. A class whose `complete()` is not
the ABC's (overridden, or another task class listed first) is refused at
construction. `stardag tasks check` reports a missing one as not complete,
and `stardag build --dry-run` lists incomplete external tasks and references
as failing the build.

### Configuration

- **A `.stardag/config.toml` directly in a home directory is never taken
  for a project config.** With `HOME` overridden, the real home's
  `~/.stardag/config.toml` used to be found as a _project_ config from any
  working directory below it, profile and registry included. The home
  directory is now recognised from the account database (`pwd`) as well as
  from `HOME` (POSIX; on Windows only `Path.home()`). A deployment that
  overrides `HOME` and keeps a project config in the service user's own
  home no longer finds it: move it to a subdirectory, or point `HOME` at
  that directory so it is read as the user config.
- **The fallback default target root follows the current home directory**,
  resolved when config loads rather than once at import, via the new
  `stardag.config.paths.get_default_target_root()`.

### Testing

- `stardag.testing.hermetic_stardag_config(root)` runs the enclosed code
  offline and isolated from the developer's stardag config: `STARDAG_*`
  unset, `HOME` on an empty directory under `root`, an offline config with
  a local target root, and the registry provider reset. Use it in an
  autouse fixture so no test reaches the registry a default profile names.
  It overrides providers in this process only: run subprocesses with
  `STARDAG_NO_REGISTRY=1`, and `chdir` to a temp directory before a test
  reloads config, since a reload still reads a genuine project config.
- `stardag.testing.no_http_requests()` makes every httpx (and aiohttp)
  request raise: a tripwire for code meant to stay offline.
- `InMemoryRegistry` follows the registry's reference rules, including the
  frontier's `blocked` list.

### New public API

- `sd.CompletedTaskReferenceABC`, `sd.CompletedExternalTaskABC`.
- `allow_reference_completion=` on the build entry points listed above.
- Exceptions: `sd.TaskNotRunnableError`, `sd.ReferenceIncompleteError`,
  `sd.ReferenceBlockedError`, `sd.ReferenceYieldedError`,
  `sd.ExternalTaskIncompleteError`, `sd.ReferencesUnsupportedError`.
- `stardag.testing.hermetic_stardag_config`,
  `stardag.testing.no_http_requests`.
- `stardag.config.paths.get_default_target_root()`.

---

## v0.31.0 — Large yields register, S3 discovery is faster

Released 2026-11-28 together with the registry server `server-v0.10.0`. The
SDK needs nothing from it: either can be upgraded first.

### Upgrading

- **No code changes.** Nothing is renamed or removed, and there is no
  migration.
- **Self-hosted deployments** upgrade with `stardag self-host upgrade`, which
  now defaults to `0.10.0`.
- **Against a `server-v0.9.0` registry** large yields register too. A yield
  request that carries closure tasks but none of the yielded children (one
  child whose closure alone spans a request) is refused by the older server
  at validation, with nothing applied. The SDK then resends it yielding the
  request's last item. That item is already upstream of a later child, so
  the parent's extra dynamic edge gates nothing, but it is stored and shows
  in the explorer graph. `server-v0.10.0` accepts the request as sent, and
  the stand-in edge is not created.

### A yield larger than one request no longer fails

A task that yields children whose static closure, together with the
children, exceeded 1000 items (the registry's per-request cap) failed with:

```
Register 1000 member(s) of plan <plan_id> failed (HTTP 409): the plan is sealed
```

The SDK sent the part that did not fit beside the children through
`POST /plans/{id}/members`, which a sealed plan refuses, and a plan is always
sealed by the time any task runs. The yielding task failed, and the build
with it. Only yields that fit in one request worked.

Every request of a yield now goes through `/yield`, which writes into a
sealed plan by design. The children and their closure are cut in post-order,
so each task's upstreams arrive in its own request or an earlier one. Each
request yields the children it carries, and only the last one suspends the
parent. Retries stay safe: every request has its own `batch_id`, so one
whose response was lost is replayed rather than applied twice.

`yield []` sends nothing, and the task carries on, as before.

### S3 completion checks reuse one client

`S3FileSystem` opened a new aioboto3 client for every `exists_aio`,
`download_aio` and `upload_aio`, paying for client construction and a TLS
handshake each time. Discovery checks completion with one `HEAD` per
S3-backed task, so this setup dominated: discovering about 500 such tasks
took 13 s, about four times what a shared client takes.

The async operations now share one client per event loop. It is created on
the loop's first S3 call and closed when the loop shuts down (as
`asyncio.run` does, and now `build_sequential` too). Nothing is needed from
build code.

- **Connection pool:** 64 connections, above every builder's default
  `max_concurrent_discover` (botocore's default is 10). To run discovery
  wider, raise it with `STARDAG_TARGET_S3_MAX_POOL_CONNECTIONS` or
  `S3FileSystem(max_pool_connections=...)`.
- **Early close:** `await file_system.aclose()` closes the running loop's
  client; the next call opens a new one. It is new on `RemoteFileSystemABC`,
  where it does nothing by default, so custom file systems need no change.
- **Sync operations** already shared one boto3 client and are unchanged.

### Testing

`stardag.testing.InMemoryRegistry` now refuses new structure through
`/members` on a sealed plan, as the registry does, so a test against it fails
where the server would. `InMemoryRegistry(accepts_empty_yielded=False)`
behaves like a `server-v0.9.0` registry for the closure-only yield request
above.

### New public API

- `RemoteFileSystemABC.aclose()` (no-op default), implemented by
  `S3FileSystem` and forwarded by `CachedRemoteFileSystem`.
- `S3FileSystem(max_pool_connections=...)` and
  `STARDAG_TARGET_S3_MAX_POOL_CONNECTIONS`.
- `InMemoryRegistry(accepts_empty_yielded=...)`.

---

## v0.30.2 — Deterministic ids for sets of sets and sets of models

Released 2026-11-16. SDK only: no server upgrade is needed.

`HashableSet` sorted its members by their own value. That is not an order for
every type:

- **Sets of sets** (`HashableSet[HashableSet[str]]`): sets compare by
  inclusion, so two disjoint member sets are neither less nor greater, and
  the sort kept the set's iteration order. For strings that order depends on
  `PYTHONHASHSEED`, so the same task got a different id in each process, with
  no error.
- **Sets of models** (e.g. `HashableSet[A | B]` of `StardagBaseModel`s):
  models define no `<`, so computing the task id raised
  `PydanticSerializationError`.

Members are now sorted by value only where every pair of members compares,
and by their canonical JSON otherwise. Both cases above now give one id
everywhere.

### Will my task ids change?

Not for sets whose members were already ordered by value: sets of `int`,
`str`, `float`, `bool`, tuples of these, `str`/`int` enums, tasks, nested
sets where each member contains the previous one, and any custom `sort_key`
that orders its members. Their order is unchanged, and tests pin ids computed
before this release.

One family does change: a `HashableSet` whose members are, or contain, sets
of **non-string** values (`int`, `float`, `bool`, `None`, int enums) that do
not all contain one another, such as
`frozenset({frozenset({1, 2}), frozenset({3})})`. Its id was stable across
processes, because Python does not randomise the hashes of those values, but
its order was Python's internal set order, which no canonical rule can
reproduce. Such tasks get a new id, so their outputs are recomputed once.

A set of **string** sets that do not all contain one another, such as
`frozenset({frozenset({"x", "y"}), frozenset({"a"})})`, also gets a new
order, but it had no stable id to keep. Python seeds string hashes per
process, so its old order, and therefore its id, already differed from run
to run. This applies only to sets _of_ sets: a plain set of strings
(`HashableSet[str]`) was always sorted by value and keeps its id.

The workaround from earlier versions,
`HashSafeSetSerializer(sort_key=lambda _: 0)`, is no longer needed. It still
works and gives the same ids as before.

---

## v0.30.1 — Type checkers see stardag models as frozen

Released 2026-10-30. SDK only, and typing only: nothing changes at runtime,
and no server upgrade is needed.

`StardagBaseModel` and `BaseTask` have always been frozen at runtime, through
`frozen=True` in `model_config`. Type checkers don't read `model_config`, so
pyright treated every task as mutable and therefore unhashable. Putting a task
in a set literal or using it as a dict key took a type ignore:

```python
frozenset({Train(seed=1)})  # was: "Set entry must be hashable"
```

That now type-checks, and writing a field (`task.x = 1`), which already raised
at runtime, is now a type error as well.

### New type errors you may see

Seeing models as frozen has three side effects. Each is reported only by the
type checker; the code behaves as before.

- **Writing a private attribute is a type error**, although pydantic allows it
  on a frozen model. That includes deriving one in `model_post_init`. Keep the
  assignment and add `# pyright: ignore[reportAttributeAccessIssue]`, or call
  pydantic's `__setattr__` explicitly, which type checkers don't check against
  the frozen flag:

  ```python
  def model_post_init(self, context: Any) -> None:
      super().model_post_init(context)
      super().__setattr__("_double", 2 * self.x)
  ```

  Not `object.__setattr__`: for a declared `PrivateAttr` it writes past
  pydantic's private-attribute storage, which keeps the old value, and that
  storage is what stardag's runtime-state pre-flight reads.
  (For reactive builds, private attributes were already discouraged: the
  rebuild from the registry does not carry them.)

- **Mixing a plain pydantic model into a stardag model is an error.** For
  `class MyTask(sd.Task[int], SomeBaseModelMixin)`, pyright reports "A frozen
  class cannot inherit from a class that is not frozen". Make the mixin a
  `StardagBaseModel`, or give it `frozen=True` as a class keyword.
- **There is no typed opt-out of frozen.** `class M(StardagBaseModel,
frozen=False)` reports "A non-frozen class cannot inherit from a class that
  is frozen", and `model_config = ConfigDict(frozen=False)` is ignored by the
  type checker, so such a model is still typed as frozen. Stardag models are
  meant to be frozen anyway, since a task's id hashes its fields.

Mypy is largely unaffected: it doesn't seem to apply the frozen default this
way, and pydantic's mypy plugin already reads `model_config`.

---

## v0.30.0 — Stable references to tasks

Released 2026-10-28 together with the registry server `server-v0.9.0`.

Code that keeps important tasks (a key dataset, a trained model) as constants
built from factories and defaults silently re-keys them when those defaults
change. This release adds stable handles to tasks that already exist, and the
tooling to find, pin, document and compare them. Start with
[Stable References to Tasks](https://stardag-dev.github.io/stardag/concepts/task-references/).

### Upgrading

- **Upgrade the server first.** `server-v0.9.0` carries two migrations:
  task tags and descriptions (with search indexes built `CONCURRENTLY`, so the
  `task` table stays readable while they build), and plan-only builds (a
  `plan_only` column and a new `registered` build status). Once a `registered`
  build exists, rolling the image back needs the migration's downgrade first:
  an older server cannot read that status. Self-hosted deployments upgrade
  with `stardag self-host upgrade`, which now defaults to `0.9.0`.
- **Against a `server-v0.8.0` registry** references, `from_registry` with a
  pinned instance and the committed task store keep working (a pinned
  instance is read through `GET /tasks/{id}` when the server has no
  `GET /instances/{id}`, among the task's newest 500 instances). Tags,
  search, `stardag tasks annotate` and plan-only builds need `server-v0.9.0`;
  `sd.register` against an older server raises `PlanOnlyUnsupportedError`.
- **Redeploy Modal apps** to pick up the worker-side fixes below (a dropped
  connection to a Modal Volume is retried).

### Stable references to tasks

- **Pin a task in the repo:** `stardag tasks ref <task-id> --write` (or
  `sd.write_to_store(tasks)`) writes the task's instance body into a committed
  task store (`[tool.stardag] task_store` in the package's `pyproject.toml`),
  normalized and content-addressed, so shared upstream tasks are stored once
  and a changed pin diffs readably. `MyTask.from_store(task_id,
instance_hash=...)` loads the real task eagerly, offline, with no registry
  or profile; `model_copy` derivation from a pinned task works.
- **Reference a registered task:** `MyTask.ref(task_id, instance_id=...)` (or
  `sd.task_ref(MyTask, ...)`) is a typed placeholder that fits
  `TaskLoads[...]` fields, gives downstream tasks the same ids as the real
  task, and is hydrated when a build starts (`.hydrate()` in driver code).
  An unpinned reference resolves to the instance whose execution completed
  the task.
- **Imports resolve themselves:** store files record each class's module, and
  `[tool.stardag] task_modules` (with `!pattern` excludes) is imported on a
  lookup miss, so no module has to import every task class by hand. A task's
  namespace is never read as an import path.
- **Register without running:** `sd.register(tasks, tags=..., task_description=...)`
  registers tasks and their static dependencies without executing anything,
  and returns one pinned reference per root. `sd.build(..., plan_only=True)`
  does the same registration but returns the build's `BuildSummary`, with
  status `REGISTERED`.
- **Find and document tasks:** tags and a description on each task
  (`stardag tasks annotate`, editable in the UI), `stardag tasks list
--tag/--name/--search`, and search on the UI's `/tasks` page.
- **Compare two tasks** in the UI: "Compare" on a task's parameters opens a
  structured diff against another task of the same type.
- **Test offline:** `InMemoryRegistry.add_instance(body=, task_id=,
instance_id=)` seeds a recorded body; `sd.task_from_body` validates a body
  you hold.

### `stardag.TaskRef` is now the typed task reference; the old one is `TaskSlug`

`stardag.TaskRef` used to be a small frozen dataclass of a task's `name`,
`version` and `id`, with a `slug`. That name now belongs to the typed task
reference returned by `MyTask.ref(task_id, instance_id=...)` (see the
"Reference Existing Tasks" how-to). The dataclass is unchanged under its new
name, `stardag.TaskSlug`.

- `sd.TaskRef.from_task(task)` keeps working: it returns a `TaskSlug`, with
  a `DeprecationWarning`.
- `sd.TaskRef(name=..., version=..., id=...)` raises a `TypeError` naming
  `sd.TaskSlug`.
- `isinstance(x, sd.TaskRef)` no longer matches the dataclass.

**Migration:** replace `sd.TaskRef` with `sd.TaskSlug` wherever the
name/version/id record is meant:

```{.python notest}
slug = sd.TaskSlug.from_task(task).slug  # was: sd.TaskRef.from_task(task).slug
```

### `AliasTask` is deprecated in favour of `Task.ref`

`AliasTask` keeps working and warns once per process when constructed.
Replace `sd.AliasTask[Model].from_registry(task_id)` with
`MyTask.ref(task_id, instance_id=...)`, which is typed by the referenced
class and hydrated from the registry at build start.

### A task field named `ref` or `from_store` shadows the new methods

`ref` (on every task class) and `from_store` are new class-level methods. A
task class with a **field** of either name keeps working, but pydantic warns
at class definition, pyright reports an incompatible override in your code,
and that class has no `.ref()` / `.from_store()`. Use the function forms,
`sd.task_ref(MyTask, ...)` and `sd.task_from_store(MyTask, ...)`, or rename
the field.

### Other fixes

- A git install, an editable install or an image built from a source
  checkout reported a version counted from the server's tags (e.g.
  `0.7.1.devN`) instead of the SDK's. Releases were unaffected, but a Modal
  image built from a non-editable checkout at a release commit could pin a
  wrong PyPI `stardag`.
- A dropped connection while checking a Modal Volume target is retried
  instead of failing the build.
- A delete retried after a lost response, whose first attempt had succeeded,
  no longer fails with "not found".

### New public API

- `Task.ref` / `sd.task_ref`, `TaskRef`, `sd.resolve_refs`,
  `sd.clear_hydration_memo`.
- `Task.from_store` / `sd.task_from_store`, `sd.write_to_store`.
- `sd.register` / `sd.register_aio`, `sd.build(..., plan_only=True)`.
- `sd.task_from_body`; `from_registry(task_id, instance_id=...)`.
- `TaskSlug` (the former `TaskRef` dataclass).
- Errors: `TaskRefHydrationError`, `TaskRefNotHydratedError`,
  `TaskClassNotRegisteredError`, `PlanOnlyUnsupportedError`.
- `InMemoryRegistry.add_instance`; the registry client's `task_annotate`,
  `task_instance_get` and `tasks list` filters.
- CLI: `stardag tasks ref [--write]`, `stardag tasks annotate`,
  `stardag cache clear`.

---

## v0.29.0 — Reactive builds that recover

Released 2026-10-28 together with the registry server `server-v0.8.0`. Three
behaviour changes can affect existing code; each has its own section below.

### Upgrading

- **Redeploy each Modal app** with `stardag modal deploy` after upgrading.
  The tick and worker changes below (reconciliation, the worker rule,
  resilience under the rate limit, the `retries` warning) run inside the
  deployed app, so an app deployed with 0.28.0 keeps its old behaviour.
- **The server upgrade** is one additive migration (one nullable column).
  Against a `server-v0.7.0` registry the SDK keeps working, but upgrade
  the server to get reconciliation: the older registry refuses the
  conditional end of an unspawned claim, and a tick that is refused stops
  reconciling for the rest of its run, recorded calls included. What it
  leaves is left to the claim's TTL, as in 0.28.0. Self-hosted deployments upgrade with
  `stardag self-host upgrade`, which now defaults to `0.8.0`.

### A missing `run()` is reported at construction, not class definition

A task class implementing neither `run()` nor `run_aio()` still raises
`TaskImplementationError`, but now when it is first constructed rather than
when its class body executes. The earlier check rejected the empty class
cloudpickle builds while unpickling a task class it took by value (one
defined in `__main__` or a function), so such a task could not cross a Modal
call. Nothing changes for a correct task. A test asserting the error around a
class body should assert it around the first construction instead.

### Reactive builds check for state the instance body drops

A reactive tick rebuilds each task from the instance body the registry
stores, which holds neither private attributes nor fields declared
`exclude=True`. The trigger now compares each task with its rebuild:

- **Refused:** an excluded field holding plain data (strings, numbers,
  containers or models of those) that the rebuild does not reproduce, for
  example `handle: str | None = Field(None, exclude=True)` set to a value.
  The `TaskModulesError` names the class and the field. An untouched
  excluded field with a `compat_default` is refused too, because the tick
  gets the `compat_default`. Make the value a regular field, derive it inside
  `run()`, or drop the `compat_default`.
- **Warned, once per class and attribute:** a private attribute holding
  plain data the rebuild does not reproduce. A value derived inside
  `requires()`, `output()` or `run()` is fine to ignore, since the tick
  derives it again. An excluded field whose value cannot be compared (no
  value equality) is warned about too.
- **Silent:** private attributes holding opaque values, such as a lock, a
  `uuid4` or `datetime.now` default, or a numpy array.

Resident builds are unaffected.

### A run function that delegates to a `Runner` must say so

Who reports a Modal task's start, end and yields is now decided by the app's
`run_function` at deploy time, through its `reports_lifecycle` attribute.
`Runner` and its subclasses have it, and anything without it is taken not to
report, so the build engine reports for it. This fixes custom run functions
whose tasks stayed `RUNNING` forever under `build_spawn` / `build_remote`.

**Migration:** a run function that delegates to a `Runner` without
subclassing it (a plain function or wrapper calling a `Runner` instance)
must declare `reports_lifecycle = True`:

```{.python notest}
class MyRunFunction:
    reports_lifecycle = True  # the delegated Runner reports

    def __init__(self):
        self._runner = Runner()

    def __call__(self, task, *, env_overrides=None):
        return self._runner(task, env_overrides=env_overrides)
```

Without it:

- `build_trigger(reactive=True)` refuses the app, because reactive scheduling
  needs a self-reporting run function.
- Resident builds still complete, but the delegated `Runner`'s reporting is
  switched off and the engine reports instead. Worker-side features go with
  it: cooperative cancellation checkpoints
  (`stardag.cancellation_requested()`), and the preemption and timeout
  classification of an interrupted task, which is then recorded as an
  ordinary failure. Nothing is reported twice.

### A raw value passed to `Depends[T]` is rejected under PEP 563

In a module with `from __future__ import annotations`, `@task` read every
parameter annotation as a string and never saw the `Depends` marker. A
`Depends[T]` parameter then accepted a raw value as well as a task, and a
correctly typed class task warned of a bogus generic mismatch. The decorator
now resolves the annotations first, so such a module behaves exactly like
one without the import: the warning is gone, and **passing a raw value where
a `Depends[T]` task is expected is now rejected**, as it always was without
the future import. Pass the task that produces the value instead.

### A reactive worker whose start went unrecorded runs nothing

A reactive tick now reconciles its build's claims at most once a minute. A
claim whose Modal call returned or raised without reporting is ended and its
task re-run or failed; a claim whose spawn never recorded a ref is ended after
10 minutes (`unspawned_grace_seconds`), so a tick that died between claim and
spawn no longer holds a task for the claim's full TTL.

What makes the second case safe is a new rule for the worker: **a Modal worker
whose start report gets no answer reads the ledger, and does not run the task
unless its own ref is recorded there.** It reports nothing, and the tick
re-drives the task, so a container that landed late can never run alongside
its replacement. This is the one exception to stardag's fail-open start.

`Runner` keeps the rule. A custom run function keeps the old claim-TTL
behaviour for unspawned claims unless it declares `keeps_worker_rule = True`,
which it should do only if it delegates to a `Runner`. The reconcile round is
tuned by the new `TickConfig` settings `reconcile_interval_seconds` (60) and
`unspawned_grace_seconds` (600).

### The rate limit is retried, and the tick backs off under it

The SDK re-sent a registry 429 only for the v1 code, so under the v2 server
every rate-limited write failed at once, end reports and lease releases
included, and orphaned claims stalled builds until the claims expired. A
rate-limited request is now waited out (at least the server's `Retry-After`,
at most about 150 s in total) and re-sent on every route. Waits are logged
and counted under `HTTP 429` in `transport_retry_counts()`.

A tick no longer abandons its other claims when one member's call fails. It
admits spawns adaptively: after a rate-limited pass it admits half as many,
growing back per clean pass. **The default `max_concurrent_actions` drops from
50 to 16.** A tick that ends on a registry outage leaves its build flagged and
spawns nothing; time-based recovery from there is the watchdog's, so deploy it
for unattended builds. On the server side, the writes that finish running work
(end reports, claim and lease renewals, lease release, notify) no longer
count against the ordinary write limit.

### `retries=` on a worker: what it recovers, and a deploy warning

Under the default `Runner`, Modal's `retries` does **not** re-run a task that
raised: the worker records the failure, which ends the execution. A retry
re-runs the task only when the attempt recorded nothing (an exception before
the failure report, or a function timeout the task did not catch). The docs
said otherwise and are corrected. `stardag modal deploy` now warns about a
self-reporting worker with `retries` above zero; it is a warning, not a
refusal. Retry transient errors inside the task, and a real failure with
`stardag tasks retry` or a re-trigger. `FunctionSettings.retries` also accepts
a `modal.Retries` now.

### Other fixes

- A deployed resident builder (`build_spawn`, `build_remote`,
  `build_trigger(reactive=False)`) claims detached executions with the
  worker's timeout plus grace instead of the registry's one-hour default, so a
  task running longer than an hour no longer loses its claim mid-run.
- A hybrid `sd.build()` with Modal workers no longer fails a task that already
  succeeded with "The claim moved on while the execution was being started".
- `model_copy(deep=True, update=...)` works on pydantic 2.14 for a task with a
  non-copyable cached value.
- A detached claim always names its executor, so `stardag builds stop` and the
  UI give a definite reason for each execution.

### New public API

- `TaskExecutorABC.detached_executor_name()`, `reconciles()` and
  `probe_detached()` (implemented for Modal).
- `reports_lifecycle` and `keeps_worker_rule` attributes on a run function.
- `TickConfig.reconcile_interval_seconds` and `unspawned_grace_seconds`.

---

## v0.28.0 — Wake-ups that arrive

Released 2026-10-08 together with the registry server `server-v0.7.0`. No
breaking API change; one upgrade step for Modal apps.

### Upgrading: redeploy Modal apps before triggering them

Modal calls now carry a task as its instance body instead of a cloudpickle
(see below). A receiver on 0.28.0 still accepts a pickled task, so a tick
from an older deployment keeps working, but **an app deployed with an older
stardag cannot read the new form**. After upgrading the SDK, run
`stardag modal deploy` for each app before triggering builds on it.

The server upgrade is a single additive migration (one nullable column).
Against a `server-v0.6.0` registry the SDK keeps working: `stardag builds
stalled` answers 404 there, and the preemption-restart wait below stays
inert until the registry serves `restart_expected_by`. Self-hosted
deployments upgrade with `stardag self-host upgrade`, which now defaults to
`0.7.0`.

### A task survives a redeploy mid-build

A tick or resident build function still running deployment N used to spawn
N's pickled task onto N+1's workers, and reading a field added in N+1 raised
`AttributeError`, often on the retry of a long task, long after the deploy.
The receiver now rehydrates the task body in compat mode with the task-id
check: an added field takes its default, a removed one is dropped, and a
significant change is refused. A task that cannot be rehydrated (an
`AliasTask`, a class defined in `__main__` or a function) still goes pickled,
with a warning once per class.

### Reactive wake-ups are not lost or delayed

- A tick takes one more look at the frontier before exiting, so a lost
  wake-up flag no longer strands work.
- A tick bounds itself to 70% of its container's time limit. A busy build
  then hands over to a successor tick instead of being killed holding the
  lease (the new `lifetime_reached` outcome).
- Ticks drain wake-up candidates after every pass, and a build re-flagged
  after its tick ended is handed out at once rather than after the 120 s
  window (server side).
- CLI writes (`tasks retry/cancel/exclude`, `builds stop`) now wake the build
  they changed.
- New `stardag builds tick <build-id>` (or `--flagged`) is the manual
  fallback when no watchdog is deployed, and `stardag builds stalled` lists
  running reactive builds nobody has served for a while.

### Timeouts and preemptions told apart

A timeout whose grace-period interrupt landed mid-checkpoint was reported as
a preemption, and the task waited for a restart Modal never makes. It is now
classified as a timeout. A preemption whose restart never comes is taken
over by a tick when its 15-minute grace ends, instead of stalling the build.

### Other fixes

- **Registry answers lost in transit are retried**, the response body
  included: up to three retries with jittered backoff on timeouts, network
  errors, truncated bodies and gateway errors. `build_create` mints the build
  id client-side, so a re-sent create finds its own build.
- **`Task.model_copy(update=...)` no longer keeps the source's id.** Cached
  `id`, `instance_hash` and instance body are recomputed for the copy.
- **No spurious "Dropping stored field(s)" warnings** for union members
  pydantic only probed during rehydration.

### New public API

- `RegistryABC.build_list_stalled()` (the default raises
  `NotImplementedError`; custom registries need not implement it).
- `TickSummary` gains `linger_extended_unflagged` and `restart_awaited`, and
  the `lifetime_reached` outcome.

See [CHANGELOG.md](CHANGELOG.md) for the full list.

---

## v0.27.0 — Every fact gets its own home

Released 2026-09-25 together with the registry server `server-v0.6.0`: the
next minors, not a new major, and **breaking** all the same — see below.

### Upgrading: the registry starts empty

The v2 migration drops all v1 build, task, event, deployment, artifact and
concurrency-limit records, and what hangs off them (dependencies, limit
keys, tick summaries, locks); users, workspaces, environments, memberships,
invites, API keys and target roots are kept. A registry holding v1 rows
refuses to migrate unless `STARDAG_ACCEPT_V2_DATA_LOSS=1` is set for the
migration run (`stardag self-host upgrade --accept-data-loss` sets it for a
self-hosted deployment on Modal). Take a `pg_dump` first if the history
matters.

Task outputs are not registry data: targets in the target roots are
untouched. A new build over previously built tasks finds their targets
complete and registers them as complete; nothing is recomputed. What is not
carried over is their provenance: the registry no longer knows which
upstreams those tasks were built from, so they appear as complete leaves
until something rebuilds them.

The SDK and the server upgrade together: a 0.27.0 SDK fails against a
0.5.x registry on its first call (a 404: the `/api/v2` routes do not exist
there), and a 0.6.0 registry serves its registry routes only under
`/api/v2` (auth, UI, workspace and target-root routes stay under `/api/v1`,
so logins and the UI are unaffected).

The hosted registry at stardag.com is in beta, intended for demo and
evaluation use; it moves to v2 with this release and its v1 history is not
kept. Anyone relying on a registry in production should self-host.

### What changed, and why

v1 kept a task's identity and its state on one row. Everything that went
wrong in reactive scheduling over the last releases traced back to that
row: non-identity parameters were frozen at their first registration, so
they moved into a per-build config that then had to be carried into every
process of the build; dependency edges were keyed by a scope string that
joined to nothing; "the tasks of this build" was a scan of the event log
that five places read five ways; and registration and claim arbitration
locked the same row. Each fix was sound and each one added a seam.

v2 gives each of those facts its own home:

- a **task** is a completion — the promise its task id makes, its status
  and its claim — and holds no parameters;
- a **task instance** is a task as constructed under a scope, with its full
  parameter body and its dependency edges;
- a **plan** is one build's request under one scope, with an explicit
  membership;
- a **deployment** is one `stardag modal deploy` (or one local code id);
- an **execution** is one claim granted, recorded at both of its ends.

The scope is `(deployment, settings)`: the pair under which a task's
structure is deterministic. The claim is still the only thing builds
coordinate on, completion is still global, and the registry still follows
the target rather than anyone's say-so. What goes away is the machinery
that stood in for these relations: the build config and its transport,
scope-key strings, phantom tasks, the lock table and the version gate.

The principles this rests on, with the limits each one accepts, are in
`docs/design/principles.md`; the design is
`docs/design/registry-v2/design.md`.

It is a new line, not an upgrade in place. SDK, server, CLI and UI change
together, and there is no compatibility with v1 in either direction.

### What changes for you

**Python 3.11 or newer; 3.10 support removed.**

**One flag instead of significance levels.** A parameter either is part of
the task id or is not:

```python
from typing import Annotated

import stardag as sd


class Train(sd.Task[str]):
    dataset: str
    epochs: int = 10
    # Not part of the task id; stored with the instance, passable at init.
    num_workers: Annotated[int, sd.StardagField(significant=False)] = 4
```

`StardagField(significance=...)` and `StardagField(hash_exclude=...)` raise
`TypeError` naming the replacement. Use `significant=False` for anything
that was `dependencies_only`, `execution_only` or excluded from the hash.
`compat_default` works as before, on significant fields.

**The rename moves no task id.** The task id hashes exactly the fields it
hashed before: the hash-mode dump drops a `significant=False` field the way
it dropped a `hash_exclude=True` or non-identity field, and nothing else
about the dump changed. Replacing `hash_exclude=True` with
`significant=False` (and dropping `significance=`) leaves every id where it
was — a consumer of the release candidate with 132 module-level task
instances dumped byte-identical ids under 0.23.0 and under 0.27.0rc1 after
the rename — so existing targets stay complete.

A non-significant field is an ordinary parameter now. It is passed at init,
stored on the task instance and rehydrated from it; the v1 rule that levels
2 and 3 came only from the build config is gone with the build config.

**Settings instead of the build config.** Build-wide values a task reads
but that do not change its output — a thread count, a feature flag — are
passed as `settings`, a flat mapping of environment variables applied in
every process of the build:

```python
sd.build(root, settings={"MYAPP_THREADS": "8"})
app.build_trigger(root, settings={"MYAPP_THREADS": "8"})
```

```bash
stardag build mypkg.dags:root --settings MYAPP_THREADS=8
```

Read them at run time through a pydantic-settings class, not at import
time: a warm container imports before it knows its build. The contract is
the one the task id already states: **settings may change which upstreams
a task has and how it runs, never what it writes.** Completion is global,
so a setting that changed output would let one build reuse another's
different result; anything that affects output is a significant parameter.
Keys starting `STARDAG_` or `MODAL_` are refused, and settings are not for
credentials. `build_config`, `sd.build_config_scope`, `sd.get_build_config`
and `sd.set_build_config` are removed.

A process holds one settings owner. Concurrent `sd.build()` calls share it
when their settings are equal; a resident build under different settings,
or a tick, worker or bootstrap's scoped settings crossing a resident
owner in either direction, raises `SettingsError`. Deployed ticks,
workers and the bootstrap run one input per container, and `stardag
modal deploy` refuses a `max_concurrent_inputs` above one on them.

**Two errors at the trigger, where v1 found the problem later.** Each
distinct instance is round-tripped once at registration; a field whose
serialization is not a fixed point (an unsorted set, a naive vs aware
datetime, `-0.0`, a numpy scalar) raises `UnstableSerializationError`
naming it. You can run the same check in a test with
`sd.check_serialization_stability(task)`. It is cheap, and quiet on
ordinary code: on a codebase with 105 distinct instances using floats,
tuples, frozensets and custom serializers it flagged nothing. Two different constructions of
one task id in one build raise `InstanceConflictError`, with both
construction paths: a build is one request, and one plan holds one instance
per completion.

**Deployments are the scope.** `stardag modal deploy` now mints a
deployment id, `STARDAG_DEPLOYMENT_ID`, bakes it into the app, and records
the deployment with the registry before the deploy and activates it after.
A running reactive build follows the app's current deployment: the first
tick on new code re-plans it, and a tick on old code exits `superseded`. A
redeploy of unchanged code is a new deployment too, so running builds
re-plan and a task that had yielded can re-run its pre-yield work.

A local `sd.build()` plans under a local deployment keyed by its code id —
`STARDAG_CODE_ID` if set, else a clean git commit, else a fresh id — so
local builds at the same clean commit share structure and a dirty tree never
does. A hybrid build whose tasks run on a Modal app plans under that app's
current deployment; keeping your local code in step with it is on you, as it
was with v1's clean-tree sharing.

**The CLI.** `stardag build <module:attr>` triggers a build from the
command line. `stardag builds stop` works over the execution ledger:
`--not-in-current-plan` lists the executions a rollover left running under
an old plan, and `--mark-lost` ends in the ledger an execution that cannot
be stopped. New: `stardag executions list`, `stardag plans show` and
`plans list`, `stardag deployments list` and `deployments show`, `stardag
tasks check` (runs `complete()` locally and prints the observation).
`stardag tasks list` pages by status (v1's age and name filters are gone),
and `stardag concurrency-limits` stays (`list`, `set`, `delete`,
`holders`; no `evict`: a slot is released by ending its execution). Removed:
`stardag builds cleanup`.

**Nothing marks a task incomplete by fiat.** The only way out of COMPLETED
is a build observing the target missing. To re-run a task, delete its
target and trigger a build; to change what it produces, change its task id
(bump `__version__` or add a significant parameter), which re-keys its
downstreams on its own.

**Custom registries and executors.** `RegistryABC` and `APIRegistry` are
rewritten around plans, members, seal and yield, on `/api/v2`.
`RegistryTooOldError`, `SDKVersionUnsupportedError`, `ScopeMismatchError`
and `BuildConfigMismatchError` are removed. A custom registry needs
rewriting against the new ABC; `stardag.testing.InMemoryRegistry` is the
reference that follows the server's seams.

### Migration

There is none, by design.

- **An existing registry starts empty on v2.** Point v2 at a new database,
  or run the migration on the existing one: it **drops the v1 core tables**
  (builds, tasks, events, dependencies, artifacts, limit keys, tick
  summaries, locks, deployments and concurrency limits) and creates the v2
  ones — refusing while v1 builds or tasks exist unless
  `STARDAG_ACCEPT_V2_DATA_LOSS=1` is set (see "Upgrading" above).
  Concurrency limits are among them: set them again after the
  upgrade (`stardag concurrency-limits set <key> <max_concurrent>`, or
  `PUT /api/v2/concurrency-limits/{key}`). Users, workspaces,
  environments, members, invites, API keys and target roots are
  untouched. Downgrade is not supported. Targets are not touched either,
  so the first v2 build of an existing DAG observes its complete tasks and
  does not re-run them.
- **Upgrade the SDK and the server together.** A v1 SDK cannot talk to a v2
  registry, and a v2 SDK against a v1 registry fails on its first call:
  the routes it calls do not exist there. Finish or cancel running v1 builds
  first; they cannot be resumed on v2.
- **Redeploy every Modal app** with the v2 `stardag modal deploy`, so each
  has a recorded, activated deployment. A tick whose deployment the
  registry does not know cannot create a plan.
- **Change your code**: `significance=` and `hash_exclude=` to
  `significant=False`; build-config fields and `build_config_scope` blocks
  to `settings`, read through a settings class; v1 CLI invocations to their
  v2 commands (above).

### Operators

- **PostgreSQL 15 or newer.** The schema uses the column-list `ON DELETE
SET NULL (col)` form. SQLite is not supported, and the API suite runs on
  Postgres.
- **The creation quotas are per environment.** The v2 routes read
  `LIMITS_MAX_TASK_INSTANCES_PER_ENVIRONMENT_24H` (task instance rows, the
  table a non-significant parameter can inflate; 429
  `creation_quota_exceeded`) and `LIMITS_MAX_ARTIFACTS_PER_ENVIRONMENT_24H`
  (429 `artifact_creation_limit`), both charged only for rows a request
  actually inserted, so a retried request is never refused. The four
  per-workspace settings, `LIMITS_MAX_{BUILDS,TASKS,EVENTS,ARTIFACTS}_PER_WORKSPACE_24H`,
  are not read by v2: a deployment that sets them sets the two
  per-environment ones instead. `LIMITS_MAX_REQUESTS_PER_MINUTE` applies to
  every v2 write route (429 `rate_limited` with `Retry-After`).
- **`stardag modal deploy` creates before and activates after.** The
  deployment row is created before the Modal deploy, which fixes its
  generation, and activated once the deploy succeeded; a failed create or
  activation exits non-zero. If the activation never lands, every tick of
  the new code exits `superseded` and the app's reactive builds stall until
  it does: `stardag deployments list` shows the row as not activated, and
  a fresh `stardag modal deploy` records and activates a new deployment.
- **`stardag builds stop` is the hard stop**, and nothing else stops a
  container. It lists a build's unended executions from the ledger, stops
  the Modal calls it can identify, reports each one stopped, and cancels
  the build unless `--no-cancel`. `--mark-lost` ends the executions it
  cannot stop with outcome `lost`: their claims are released and any later
  report from them is refused, so use it only when the container is known
  gone or no longer matters.
- **Deleting a build is refused** while it holds a live claim or has an
  unended execution; stop it first.
- **The registry-live test tier is one run per Modal workspace.** In CI its
  job sits in a single concurrency group with a constant name, queued and
  never cancelled, because one run peaks at 45–65 containers against a
  100-container workspace limit. Run single scenarios locally against your
  own stack and leave the full tier to CI.

---

## v0.26.0 — The worker carries its identity, and nothing automatic stops a container

**Paired with `server-v0.5.0`, and the last release of the v1 line**; v2 follows as the next minor, a breaking release with its own migration notes. The server image also carries what v0.25.0's notes deferred to "the next server image": the `Stop running tasks` panel and the server half of the idempotent claim.

### A late restart can no longer evict the build that took its task over

A worker reports its own start, and that report is **non-claiming** — so
it used to be applied unconditionally: new status, new owner, new
executor fields, a fresh claim, with no check on who held the claim.

That was unreachable while a claim outlived the execution it guarded, and
v0.23.0 made it reachable on purpose. A preemption brings a claim's expiry
forward to a short restart grace, which is what turns "stalled for a day"
into "a lapsed claim in minutes". If the restart is merely _late_, the
claim lapses, a neighbour claims the task and spawns its own execution,
and then the original restart lands and its worker's start stamps over the
live holder. Two executions of one task, which is the one outcome claims
exist to prevent.

The identity minted at the claim now travels into the container
(`STARDAG_EXECUTION_ID`) and comes back on the worker's start and on its
interruption and preemption reports, so the registry can tell a live
execution's report from a superseded one's. A start naming an execution
the task no longer runs under is refused with **409
`execution_superseded`**, and nothing is recorded.

A Modal preemption restarts an input under the _same_ call id and the
restarted worker re-sends the _same_ identity, so a legitimate restart is
accepted. So is a report from an SDK or against a server that does not
send one: absence is never treated as a mismatch, in either direction of a
rolling deploy.

**Nothing is required of you unless you have written your own executor or
registry** — see the breaking note below. `submit` deliberately does
**not** take an identity: it is the method nearly every custom executor
overrides, and a worker started that way already matches its reports on
the executor reference, which is what every release before this did.

### Breaking: a custom executor or registry must take `execution_id`

Only if you subclass `TaskExecutorABC` or `RegistryABC` yourself. If you
use stardag's own executors and the API registry, there is nothing to do.

These methods gained an `execution_id` parameter in this release:

| Class             | Methods                                                                |
| ----------------- | ---------------------------------------------------------------------- |
| `TaskExecutorABC` | `submit_detached` (keyword-only)                                       |
| `RegistryABC`     | `task_start`, `task_interrupt`, `task_preempt`, and their `_aio` twins |

`RegistryABC.task_start_claim(_aio)` gained the same parameter in **v0.25.0**,
where this consequence was not called out. If you have a custom registry and
have not upgraded past v0.24.0 yet, that one is waiting for you too.

They all have defaults, and **that does not make an existing override
compatible.** The default is for callers; Python dispatches to your
override, and the engines pass the keyword unconditionally — so an
implementation still declaring the old signature raises `TypeError`,
before it spawns or reports. Add the parameter; forwarding it is enough,
and ignoring it is fine if your backend has nothing to do with it.

```python
class MyExecutor(sd.TaskExecutorABC):
    async def submit_detached(self, task, *, execution_id=None):
        ...
```

We considered inspecting the signature and dropping the keyword for an
override that cannot take it, and rejected it. That would leave your
worker unable to name its own execution, with the superseded-start
refusal and cooperative cancellation silently absent — and a missing
identity is invisible until a report is quietly mis-attributed, which is
the failure this whole change exists to remove. A `TypeError` at the seam
says what happened.

### Cooperative cancellation: the container asks, nothing reaches in

Cancelling a build marks it and releases the claims its tasks hold, and
stops there. **Nothing reaches into a running container to kill it.** The
containers find out by asking.

A worker knows its own execution's identity, and at its checkpoints it
asks the registry one question — _is this execution still the one the task
is waiting for?_ Told no, it stops **cleanly**: no output written, no
completion reported.

One more thing a cancel needed, found in review. Cancelling a _task_
releases its claim, so there is no live claim left for the rule above to
protect and the row still names the cancelled execution — a container
queued when the cancel landed would start, be accepted, and the fold
would turn CANCELLED back into RUNNING under the very execution that was
cancelled. That start is now refused too (409 `task_cancelled`), on the
principle that reviving a cancelled task is a claim's job after a reset,
never a report's.

Two checkpoints are automatic and cost you nothing:

- **The start of each attempt**, before `run()`. This catches a cancel
  that landed while the container was still queued, which on a wide
  fan-out is most of them. It costs one registry read: the worker's own
  start report answers half of it for free — a start naming a superseded
  execution is refused — but a successful start says nothing about
  whether the build is still running.
- **Each dynamic-dependency yield**, where the task is about to register
  children and suspend. A stopped build does not pay for another layer of
  the DAG.

For a long `run()` body, ask where _you_ know a stop is safe:

```python
import stardag as sd


class TrainModel(sd.TargetTask[sd.DirectoryTarget]):
    def run(self):
        directory = self.target()
        for epoch in range(self.epochs):
            if sd.cancellation_requested():
                raise sd.ExecutionCancelled()
            train_one_epoch(directory)
        directory.mark_done()
```

`cancellation_requested()` is throttled — 30s by default,
`STARDAG_CANCELLATION_CHECK_INTERVAL_SECONDS` — so it is cheap to call in a
loop, and it answers `False` outside a worker.

A background poll raising into arbitrary user code was considered and
rejected. It can interrupt a write halfway, which is the one thing
content-addressed targets exist to prevent, and it cannot honestly be
called "exiting cleanly".

**Raise rather than return.** Returning early from `run()` writes no output
but _is_ reported as a completion, and the backend call succeeds — which a
scheduler reads as "the worker wrote it, eventual consistency".
`ExecutionCancelled` is recognised and records nothing at all.

**Losing a task is never reported as that task's failure.** A worker that
stops itself raises out of its container, and a detached executor reports
any escaping exception as a failure — but the task it would be reported
against is cancelled or running under somebody else, and a failure report
writes through. So a worker politely agreeing to stop would have ended
with the build marking a live execution failed. Counted as a local failure
instead: the build still fails, and says nothing about a task that is not
its own. The same applies when a build's post-spawn start is refused.

**A worker never stops on silence.** An unreachable registry, a transport
failure, a server predating the endpoint and a registry with no opinion all
answer `False`. Stopping needs positive evidence, because stopping a
healthy worker destroys work while letting a superseded one finish writes a
content-addressed output nobody reads.

**One known limitation, named so you can recognise it (STA-99).** A build
that takes over a _lapsed_ claim and re-attaches to the previous
container may find that container stops itself: taking the claim records
this build's execution identity, so the container it re-attached to is no
longer the execution the task names. Four things must coincide — the task
RUNNING elsewhere with a recorded reference at registration, that claim
lapsed, this build's claim granted, and the old container still alive —
and the container only stops at its _next_ checkpoint, so a `run()` with
no dynamic dependencies and no `cancellation_requested()` call has none
left and completes normally. When it does happen you get one retried
attempt and one wasted container, under the ordinary attempt budget;
output is content-addressed, so nothing is wrong, only slower.

**Side-effecting tasks are the one real loss, and were never inside the
promise.** A task that has already written to somebody else's database or
sent an email has done so; cancellation ends the execution, not what the
execution did outside its target. When you need a container gone _now_
rather than at its next checkpoint, that is `stardag builds stop`.

Needs a registry at `server-v0.5.0` or newer. Against an older one the
worker simply has no checkpoints, which is the behaviour of every release
before this.

### Nothing automatic stops a container any more

The reactive scheduler used to end a terminal build's executions: it asked
the registry which executions the build had started and cancelled each one
at its backend. That is removed. Three production incidents came from this
area and no other, and the shape was the cause rather than any single bug —
a short-lived scheduler with no handles in memory, reconstructing "which
container is mine" from the event log in eight places that had to agree.

What replaces it is already in this release, in two halves. A worker
carries its own execution identity and asks, at checkpoints it reaches
anyway, whether it is still wanted; told no, it stops without writing
output or reporting a completion. And `stardag builds stop` is the hard
stop: it lists the build's running executions **while its claims are still
held**, which is what makes that listing exact, ends the selected calls
from your own credentials, and cancels the build last.

**What you lose:** a task whose side effects land outside its target is not
protected by either half, and never was by the drain either — a cancelled
container kept running until its backend noticed.

**What you gain:** cancelling a build can no longer kill a neighbour's
worker, which is what the incidents were.

#### Server first, and this one has no exception

Deploy the registry before tagging the SDK. The usual test for relaxing
that rule asks whether anything in the increment can _refuse_ an older
server; here the problem is the opposite direction. A new SDK against an
old registry no longer drains cancels, and an old registry releases claims
on neither route — so a terminal build, failed or cancelled, would leave
its running tasks claimed and their concurrency-limit slots occupied until
the claims expire. That is worse than either version alone.

**Self-hosters: `DEFAULT_SERVER_VERSION` moves with this.** `stardag
self-host up` pins the server image this SDK is tested against, and from
this tag that pin is `server-v0.5.0`, so `self-host up` deploys the
matching server. Running the SDK from `main` against an older self-hosted
server is the pairing described above; pass `--server-version` or upgrade
the server first.

#### A build going terminal releases its claims — cancel and fail alike

`POST /builds/{id}/fail` releases the execution claims the build holds,
where it previously wrote one event, and `POST /builds/{id}/cancel`
releases them unconditionally rather than only when passed `cascade=true`.
The parameter is now a no-op, accepted so existing callers keep working;
a later cleanup removes it.

Neither route reached the rule on its own before. What made it true in
practice, for reactive builds, was the cancel drain writing TASK_CANCELLED
per execution as a side effect of stopping containers. With the drain gone
the release moved into the transitions themselves, where it belonged.

Nothing to do — but two consequences are worth knowing.

A terminal build's tasks become available to the next build **immediately**
rather than at claim expiry. That is the point, and it is what closes the
stall where a cancelled build denied its tasks to everyone for the
executor's timeout plus the claim grace.

And the release opens a window: the next build can take a task over within
seconds, while the old container is still writing. Three things make that
safe rather than merely survivable. The output is content-addressed, so
both writers produce the same bytes. The old worker exits at its next
cooperative checkpoint, told `build_not_running`. And one whose `run()`
has no checkpoint simply runs to completion, harmlessly.

**This is still not how you stop a live build.** `stardag builds cancel`
keeps its warning, and `stardag builds stop` remains the command for a
build that is still running something: it lists the executions while the
claims make that list exact, ends those calls, and cancels last.

**One known limitation, named so you can recognise it (STA-100).** A
claiming start arriving _after_ the cancel can revive the task it just
released: the release is what removes the `task_already_running` refusal,
so a scheduler tick of the cancelled build that was already in flight — or
an idempotent retry of the very claim that was cancelled — is granted and
the task folds back to RUNNING. Pre-existing, and reachable before this
release through `cascade=true`; a plain cancel releasing widens it to the
default path.

What you see when it happens is **one wasted container and a claim held
until that container's next checkpoint**. The revived worker asks before
`run()` and is told `build_not_running`, because the endpoint reads build
status before task status, so it exits without writing output or reporting
a completion. Never a wrong result, only waste.

#### Migration: custom registries and executors

| Removed                                                                | What to do                                                                                                                 |
| ---------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `RegistryABC.build_get_executions` / `build_get_executions_aio`        | Delete the override. Nothing calls it.                                                                                     |
| `BuildExecution`, `BuildExecutions` (exported from `stardag.registry`) | Delete the import.                                                                                                         |
| `task_cancel_aio(if_executor=…, if_executor_ref=…)`                    | Drop the parameters. The engines no longer pass them; an override still declaring them is not broken, only never narrowed. |

Custom **executors** are unaffected, and `cancel_detached` stays on
`TaskExecutorABC` — but what calls it has changed, so implement it for
the right reason. Both remaining callers are **orphan handlers**: a build
engine stopping a container it spawned _itself_, in the pass that spawned
it, when the registry then refused the start (the reactive path in
`build/_reactive/_frontier_actions.py`, the resident one in
`build/_concurrent.py`). Nothing calls it to revoke another process's
work any more. `TickSummary.cancelled_refs` counts exactly those stops, so
a reader of it is measuring orphan cleanup rather than revocation.

Note that `stardag builds stop` does **not** go through it: the CLI ends
the selected Modal calls directly, from the operator's own credentials,
because the point of that command is that no server and no scheduler
reaches an execution backend.

---

## v0.25.0 — A task is rebuilt from the registry, never from a pickle

### Registry data is the only task representation

v0.24.0 made a running reactive build **follow the live deployment**: the
first scheduler tick on new code re-plans the build under its own scope and
drives on. That is only fully safe when no task object carries state from
the code that planned the build — and one did. Reactive builds also wrote
each task object as a **pickle** to the target root, under
`_stardag_builds/<build-id>/tasks/`, and a tick loaded that pickle in
preference to rebuilding the task.

Stdlib `pickle` stores classes **by reference**, so such a pickle never
carried old _code_; the class resolved to whatever the loading process had.
What it carried was old _state_: every `dependencies_only` /
`execution_only` value exactly as the writing code's defaults or config
resolved it. v0.24.0 patched around that — re-binding a pickle it could
rebuild, and **refusing the rollover entirely** for a deployment that might
store pickles it could not. This release removes the cause instead.

**A task is now rebuilt from the registry's `task_data` and the
deployment's importable code, always.** `task_data` is the registry-mode
dump — identity parameters only — so a rebuilt task resolves its level 2
and 3 fields from the build config installed where it is rebuilt, under the
code running there. There is nothing left for a redeploy to invalidate.

### What changes for you

- **`task_modules` is now required for reactive builds.** It was
  recommended; with no pickle fallback it is the whole contract. The
  default still infers `"<root package of the module defining the app>.*"`,
  and **that inferred value is now the real declaration** — it used to be
  observation-only, precisely because it gated pickle elision.
  `build_trigger(reactive=True)` on an app with no task modules (defined in
  `__main__` or a loose script, or `task_modules=[]`) raises immediately,
  before a build id is minted. Resident builds are unaffected.
- **A reactive build is refused if any incomplete task cannot be rebuilt.**
  The bootstrap dry-runs the reconstruction over the whole discovered set
  and raises `TaskModulesError` naming every offending class, its task id,
  the reason, and the `task_modules` entry that would cover it — failing
  the build in the registry and propagating on
  `result.function_call.get()`. This is what `require_pickle_free=True`
  used to do on request; it is now simply how it works.
- **Rollover has no precondition but the deployment record.** The
  `rollover_failed` refusal for "this deployment stores task pickles" is
  gone. A build now fails a rollover only when the new deployment genuinely
  cannot rebuild one of its tasks.
- **No target-root write access is needed at plan time**, on any reactive
  build. The store was the only writer, and a `modalvol://` or object-locked
  root no longer needs a carve-out.
- `StardagApp(require_pickle_free=...)` is **accepted, deprecated and
  ignored** (a `DeprecationWarning`); remove it. `BuildTaskStore` is
  removed from `stardag.build`, `run_tick_aio` no longer takes
  `task_store`, and `plan_pickle_elision` / `PickleElisionPlan` are renamed
  `plan_rehydration` / `RehydrationPlan`.
- **`AliasTask` cannot appear as an incomplete task in a reactive build.**
  Its `loads_type` is pickled bytes, and auto-unpickling registry-supplied
  bytes inside a scheduler tick is a code-execution path, so rehydration
  refuses those payloads — as it always has. It was the one case the store
  genuinely covered, and it covered nothing real: an `AliasTask` has no
  `run()`, so a complete one never reaches the frontier and an incomplete
  one is a build that could not proceed either way. What changes is that
  you are told at the trigger rather than at the stall.

### Upgrading: builds already in flight

**Pickles written by an older SDK are not read.** Deliberately — reading
one is exactly the stale-state bug this removes.

For a reactive build **already running** when you upgrade and redeploy,
the rule is: it fails at its next tick if any of its incomplete tasks is
not rebuildable from registry data, i.e. if its class is not covered by the
deployment's `task_modules`. Every other in-flight build rolls over
unaffected, because everything it needs was already coming from the
registry.

Two things make that narrow. Since v0.24.0 a deployment that might store
pickles could not roll a build over **at all** — it was failed with
`rollover_failed` — so the population that regresses is builds on an app
that has not been redeployed since. And new builds fail at the _trigger_,
synchronously, with every offending class named.

**Recommended:** before upgrading, let in-flight reactive builds on apps
that do not declare `task_modules` finish, or re-trigger them afterwards
(re-triggering an existing build id is supported and resumes it).

Leftover `_stardag_builds/<build-id>/tasks/*.pkl` files are never read or
written again and can be deleted at your convenience. Stardag will not
delete them: a target root may be immutable or append-only, and the SDK has
no business assuming otherwise.

### Stopping a build: `stardag builds stop`, and the end of `--cascade`

Ending a build that is still running something is now one command, and it
does the two halves in the order that makes them safe:

```sh
stardag builds stop <build-id> --dry-run     # what it holds; nothing else
stardag builds stop <build-id>               # stop the calls, then cancel
```

**Why the order is the whole design.** Cancelling a build releases the
execution claims its tasks hold, which is precisely what lets the next
build take those tasks over — within seconds, long before anything has
stopped the containers the cancelled build started. From that instant the
task row names _somebody else's_ execution, so acting on it either misses
the container you meant to stop or kills one you do not own. Both have
happened in production.

While the claims are still held, none of that is reachable. The row names
this build, its executor and its call id, and the whole selection is that
one check — no event-log reconstruction, no ranking, no authority rules.

`stardag builds cancel --cascade` did it the other way round and is
**removed**. Passing it now exits with the replacement command line for
the same build rather than quietly meaning something new:

```
$ stardag builds cancel <build-id> --cascade
Error: --cascade has been removed. ...
Use: stardag builds stop <build-id>
```

Plain `stardag builds cancel` is unchanged: a build-level event and
nothing else, for a build you already believe is dead. `stardag builds
cleanup` is unchanged too — it selects builds that have been idle for
hours, where there is nothing left to stop.

What `builds stop` gives you beyond the ordering:

- **Filters**, all composable: `--worker`, `--executor`, `--namespace` (a
  prefix), `--older-than`, and repeatable `--task-id`. An execution a
  filter excludes keeps running once the build is cancelled — it just no
  longer holds a claim, and its result still lands if it finishes. The
  confirmation prompt says how many are being left.
- **`--dry-run`**, which writes nothing at all, and **`--json`** for the
  selection.
- **Nothing hidden.** An execution on a non-Modal executor is listed and
  marked "not stoppable here" rather than dropped. Stardag reaches Modal
  and nothing else; the registry reaches no execution backend at all, by
  design. A hard kill is the Modal dashboard's job, and the registry UI's
  new **Stop running tasks** panel — the same list, the same filters, the
  command to copy — links each call straight to it. **The panel is part of
  the registry UI, so it ships with the next server image rather than with
  this SDK tag**; the CLI command is complete on its own and needs nothing
  from the server.

### A retried claim is no longer mistaken for a second attempt

Both engines claim a task **before** spawning it — the claim and any
concurrency-limit slots are acquired in one transaction, so a denied task
never occupies a worker — which means there is no executor reference at
claim time and never was. Without one, a retried claiming start and a
genuine second attempt of the same build looked identical.

The registry client retries a POST whose response was lost, so that
happened: the repeat was refused by the state its own first attempt
created. A refusal means somebody else holds the task, which is a correct
reason for a worker to stand down — so it did, while itself holding the
claim, and the task then sat claimed and not running until the claim
expired.

`task_start_claim_aio` now takes an optional `execution_id`. Mint one
before claiming and re-send the same value if the request is retried;
the registry grants the repeat and denies a different id from the same
build, as it always denied a second attempt. **Nothing is required of
you** — it is optional, **both engines do it for you**, and sending none
behaves exactly as before.

The resident engine is the more affected of the two. Its claim sits in a
wait-and-retry loop that polls until another build's claim frees up, so
a lost response is followed by another attempt by construction; the
reactive engine claims once per tick pass and needs the HTTP client's
own retry to reach the same failure. It needs a registry at `server-v0.5.0`
or newer to have any effect; against an older one it is ignored, which
is simply the previous behaviour. **Nothing is needed from you when that
server lands either** — the id is already being sent, so the idempotent
claim starts working for an existing install the moment its registry is
upgraded, with no SDK change and no redeploy.

Only the claim carries an identity in this release. Forwarding it into
the worker, so a container can name its own execution when it reports,
follows in the next one.

### Breaking: `TickConfig` and `TickSummary` are keyword-only

Both reactive-scheduler dataclasses are now `@dataclass(kw_only=True)`, so
any **positional** construction raises `TypeError`:

```python
# Before — worked, and would silently re-bind on the next inserted field
TickConfig(120.0, 3.0, FailMode.FAIL_FAST)

# Now
TickConfig(
    linger_seconds=120.0,
    poll_interval_seconds=3.0,
    fail_mode=FailMode.FAIL_FAST,
)
```

Keyword arguments are unaffected, and that is how every documented
example, every `tick_kwargs` payload and every call inside stardag
already builds these. Nothing else about either class changes: same
fields, same defaults, same behaviour.

The reason is the silent failure this replaces with a loud one. The
config's fields are grouped by what they mean, so a new knob belongs
beside its relatives rather than appended to the end; an insertion ahead
of existing fields re-binds a positional caller's arguments without a
word, which is how a grace period becomes a concurrency bound. This
release inserts exactly such a field (`worker_report_grace_seconds`, next
to the two budgets), which is what surfaced it.

### A `significance=` field on a nested config model now works in a build

Purely additive; nothing to change in existing code.

A chunk size or a worker count often lives on a config object held as a
task parameter rather than on the task itself. Declaring it there with
`significance="execution_only"` looked supported — init refused the value
and named a build-config key, and that key resolved under
`sd.build_config_scope(...)` — but the key was rejected the moment a build
hashed its structure scope, because only task classes were looked up. The
feature passed a unit test and failed in `sd.build` and on Modal.

Such a model is now findable by its key, which is the same shape as a
task's: its `__namespace__` and class name, or the bare class name when it
has none.

```python
class ParserOptions(sd.StardagBaseModel):
    pattern: str
    max_workers: Annotated[int, sd.StardagField(significance="execution_only")] = 4


class Parse(sd.Task[int]):
    __namespace__ = "demo"
    options: ParserOptions

    def run(self) -> None: ...


sd.build(
    Parse(options=ParserOptions(pattern="*.log")),
    build_config={"ParserOptions": {"max_workers": 8}},
)
```

One new error to know about: if two models with build-config fields
resolve to the same key, the second definition raises, naming both
classes. Give one of them a `__namespace__`. Models without such a field
are not indexed and cannot collide.

---

## v0.24.0 — Dependency structure belongs to the code, not the task id

### The idea in one paragraph

A task id is a promise about **output**: the same parameters give the same
result at the same location. It was never meant to be a promise about the
_upstream set_ the task was built from — a downstream asks for its input's
output, not for how the input got there. Until now the registry stored a
task's dependency edges as if they were part of that promise, globally and
forever, so changing a `requires()` or a fan-out width without bumping the
version left later builds gated on upstreams nothing would ever produce
again, or re-running a stale generation. This release moves the edges to
where they belong: **with the code that evaluated them.**

### What changes for you

- **Change `requires()` or a fan-out freely.** No version bump. Deploy the
  new code: new builds plan with the new structure, and a build already
  running **rolls over** to it at its next scheduler pass.
- **Runtime knobs get a proper home.** A partition size, a thread count, a
  batch width are declared with a _significance_ and given a value **per
  build** through one `build_config`, never in a constructor. The task id
  stays the same, the whole build agrees on the value, and the registry
  records identity parameters only. `hash_exclude=True` still works with
  a `DeprecationWarning`.
- **Builds that share code share discovery.** Two builds under the same
  code and config trust each other's yielded dependencies, so an expensive
  pre-yield section runs once per code version, not once per build.
- **Fewer surprises in the scheduler.** A cancelled or skipped task in a
  build's plan is simply reset and run; there are no "external blockers"
  and no phantom placeholder tasks any more. A build has one config for its
  life: re-triggering it with a different `dependencies_only` config is
  refused with `BuildConfigMismatchError` — start a new one.
- **One live deployment per app, as on Modal.** A _deployment_ in stardag
  is exactly Modal's: one code version of one app, recorded in the
  registry at `stardag modal deploy` and listed by
  `stardag modal deployments`. Redeploy under the same name and running
  builds follow; a branch that should run beside production is another
  app name.

### How it works, briefly

Every build carries a **structure scope**: the deployment's _code id_ (the
git SHA of a clean tree) plus a hash of the build's `dependencies_only`
config. Dependency edges are recorded under that scope, and "are all my
upstreams complete?" is answered over the scope the build is _currently
planned under_. Task _completion_ and the _execution claim_ stay global,
keyed on the task id, so caching and exactly-once execution are unchanged.
Within a scope edges only grow, so a build can wait on an upstream it no
longer needs but can never run before one it does. When the app is
redeployed, the next scheduler pass re-plans each running build under the
new code and moves its scope; workers register the dependencies they yield
under their own code's scope, so an old container's late yield never
reaches a re-planned build. The full reasoning is in
[`docs/design/scope-keyed-dependency-structure.md`](docs/design/scope-keyed-dependency-structure.md).

One contract makes the sharing sound: **environment variables may affect
how a task executes, never its output or its dependency structure.**
Anything that changes what a task writes or yields is a parameter or a
`dependencies_only` value.

### Upgrade order: server first, then SDK

This SDK requires a Registry API at `server-v0.4.0` or later (the hosted
service is upgraded first; self-hosters run `stardag self-host upgrade`).
Against an older server a build refuses to start, or to fix its scope, with
`RegistryTooOldError` rather than run over environment-global edges. An
older SDK against the new server keeps working for the builds it creates,
on a per-build scope the server assigns. A reactive build running across
the server deploy keeps its gates: the migration copies its edges into its
own scope.

An older SDK may also drive a build this release planned: its ticks and
workers know nothing about scopes, so the edges they register land in the
build's current scope. That can only add gates, never remove one, so the
build stays correct; if the old code declares an upstream the new code
dropped, the build waits on it until re-triggered. Avoid mixing SDK versions
on one build; finish the rollout and re-trigger instead.

### Migration checklist

- `hash_exclude=True` → `significance="execution_only"` (or
  `"dependencies_only"` if the value changes what is required or yielded),
  delete the argument from every constructor call, pass the value in
  `build_config` keyed `"<namespace>.<Name>"`. `AliasTask` is unaffected.
- A fan-out width or partitioning read from an environment variable → a
  `dependencies_only` field.
- Custom `RegistryABC` implementations: the four registration methods take
  keyword-only `declared_dependencies` and `scope_key`; `build_start(_aio)`
  and `build_resume(_aio)` take keyword-only `scope_key` / `build_config`;
  `build_set_scope(_aio)`, `deployment_record` and `deployment_list` are
  new with no-op defaults.
- In the UI, the Task Explorer graph follows each task's provenance (a hop
  between code versions is marked), phantom nodes are gone, and the build
  panel no longer lists external blockers.

### Also in v0.24.0

Smaller changes with a user-visible edge; the [changelog](CHANGELOG.md) has
the detail on each.

- **A Modal interruption is classified by the exception it was raised
  from, not by a stopwatch.** A function timeout and an explicit cancel are
  reported as failures; only a real preemption expects a restart, and it is
  now recorded as `TASK_PREEMPTED` so a restart that never comes is visible
  (the UI marks the claim "restart expected").
- **A build cancels only the executions it started, and actually stops
  them** (`stardag builds cancel --cascade`). A neighbouring build's running
  tasks are no longer revoked by a cancel elsewhere.
- **Two builds registering a shared task at the same moment no longer get a
  500**, and a retried scheduler-lease acquire by the holder is granted
  rather than reported as a loss.
- **Custom `RegistryABC` implementers**: besides the scope changes above,
  `task_cancel_aio` takes keyword-only `if_executor` / `if_executor_ref`,
  and `build_get_executions(_aio)` takes a keyword-only `cursor`. Update an
  external execution-list implementation before running a tick against it.

### In practice

**Declare what each parameter is for.** Only identity parameters are passed
at init; the other two are read from the build config.

```python
from typing import Annotated
import stardag as sd

class Aggregate(sd.Task[Summary]):
    __namespace__ = "reports"
    period: str                                                                      # identity: part of the id
    partition_size: Annotated[int, sd.StardagField(significance="dependencies_only")] = 100
    num_threads: Annotated[int, sd.StardagField(significance="execution_only")] = 4

    def requires(self):
        return ListExportFiles(period=self.period)

    def run(self):
        files = self.requires().load()      # the period's export: a list of file names
        chunks = [
            ChunkStats(files=files[i : i + self.partition_size])
            for i in range(0, len(files), self.partition_size)
        ]
        yield chunks                        # the slicing depends on partition_size, the summary does not
        summary = merge((c.load() for c in chunks), threads=self.num_threads)
        self._save(summary)

Aggregate(period="2026-01")                 # fine
Aggregate(period="2026-01", num_threads=2)  # raises: level 2/3 values come from the build config
```

The file list is loaded from a static upstream and sliced by
`partition_size` into one `ChunkStats` task per slice. Slicing 1,000 files
by 100 or by 500 yields different chunk tasks but the same merged summary:
the partition size shapes the structure, not the output.

**Give values per build.** One mapping, keyed by `namespace.Name`, stored
with the build and installed everywhere a task of that build is constructed.

```python
config = {"reports.Aggregate": {"partition_size": 500, "num_threads": 8}}

sd.build(Aggregate(period="2026-01"), build_config=config)          # local; also build_aio / build_sequential
app.build_trigger(Aggregate(period="2026-01"), reactive=True, build_config=config)   # on Modal

with sd.build_config_scope({"reports.Aggregate": {"num_threads": 2}}):  # in tests
    assert Aggregate(period="2026-01").num_threads == 2
```

Two builds whose `dependencies_only` values differ have different scopes
and never see each other's edges; builds whose `execution_only` values
differ share a scope. A re-trigger (`build_trigger(build_id=...)`) reuses
the build's stored config unless you pass the same one.

**Deploy new code.** Edit `requires()`, change a default partition size,
reshape a yield; commit; deploy under the same app name.

```bash
stardag modal deploy app.py     # the new code; recorded as a deployment of this app
stardag modal deployments       # code versions deployed here, newest first — the newest is current
```

```python
app.build_trigger(root, reactive=True)  # a new build, planned by the new code
```

Builds already running move too. Their next scheduler tick runs on the new
code, sees the build was planned by an earlier version, and re-plans it:
discovery again under the new code with the build's stored config, edges
recorded under the new scope, the scope moved (`rolled_over` in that tick's
summary). Containers already running finish on the old code and report as
usual; a dynamic dependency one of them yields late lands in the old code's
scope, so the re-planned build never sees it and the new code decides its
own structure. An execution the new plan no longer needs finishes on its
own; its output is content-addressed and harms nothing. Two preconditions:
the deployment must be **recorded** (`stardag modal deploy` does that, and
exits non-zero if the registry cannot be reached — re-run it, it is
idempotent), and the task store must be **pickle-free** (`task_modules` or
`require_pickle_free=True`), because a pickle carries the code it was
written by. What cannot roll over — a root whose _identity_ parameters you
changed, or a deployment that may store pickles — fails the build with
`rollover_failed`; re-trigger it as a new build.

A branch that should run beside production is another app with its own
name and its own single live version. A convention, not a feature:

```python
import os

app = sd_modal.StardagApp(f"reports-{os.environ.get('BRANCH', 'main')}", ...)
```

Deploy from a clean checkout — a dirty tree gets a one-off code id, so
every deploy of it is a new scope that shares nothing. `STARDAG_CODE_ID`
names the code where there is no git checkout (CI images, for example).

## v0.23.0 — Ten lingering builds per container, not one

The headline is two changes, both about what reactive scheduling costs to
keep alive: a lingering tick no longer needs a container of its own, and
the two things it used to derive from elsewhere now live on the build row.

A third fix rides along, independent of both, and is the one worth reading
even if you use none of this: **an app that set `concurrency_limit`,
`keep_warm`, `container_idle_timeout` or `allow_concurrent_inputs` on
`FunctionSettings` could not deploy at all**, and now can.

Additive for anyone using the Modal integration as documented; breaking
only for a custom `RegistryABC` implementation, loudly, in the two ways
listed under Migration.

**Upgrade the registry to server `0.3.0` and redeploy your Modal apps.**
Unlike the last two releases, the skew here is not free — an upgraded
registry paired with apps still running an older SDK costs containers
until each app is redeployed. See Compatibility.

### Ticks share a container

The deployed `tick` is now an `async def` registered with
`@modal.concurrent(max_inputs=10)`, so one container serves up to ten
concurrent reactive builds instead of one each. That is stardag's default
for this one function; your own apps set input concurrency through
`FunctionSettings(max_concurrent_inputs=...)`, which overrides it.

A tick is almost entirely I/O wait — read the frontier, spawn, then poll
on a sleep until the linger deadline — so the packing is close to free.
It is also what makes `linger_seconds` cheap: the resident tick driving
level after level, instead of a cold start per level, was exactly what
kept a container alive per build. Verified live at five concurrent
lingering builds, all served by one container, all completed.

**Async here is load-bearing, not stylistic.** Modal serves concurrent
inputs to a _sync_ function on threads, each running its own
`asyncio.run` and therefore its own event loop. `APIRegistry` is a
process-wide singleton whose async client is cached per loop and closed
and rebuilt when the loop changes — so two threaded ticks would tear down
each other's in-flight HTTP client. Awaiting the body keeps every tick in
a container on one loop, and therefore on one client.

**What is not packed**, deliberately: workers, which run your code and may
be CPU- or GPU-bound; the builder, which runs a whole build; the
bootstrap, which walks a DAG. Nor `tick_watchdog` — it is its own
function receiving one input per period, so packing would buy nothing in
the steady state while quietly opting a `def` into the threading above.
`tick` and `tick_watchdog` are registered from one `tick_settings`, so
"no default for the watchdog" was not enough — a declared
`max_concurrent_inputs` would have reached it too. `never_concurrent=True`
drops input concurrency for the watchdog whatever the shared settings say.
Modal accepts a sync function with `@modal.concurrent` without complaint,
so nothing downstream would have caught it.

Two supporting changes, each correct per-tick and wrong per-container: the
async client's connection pool is now sized for a shared process rather
than for one caller (ten co-resident ticks would otherwise have divided it
between them, turning a packing win into a latency regression on wide
frontiers), and the tick's two remaining blocking calls — the foreign-app
forward and the successor hand-off's spawn — moved off the event loop.

The task-module import deliberately **stays** on the loop: it imports
arbitrary user modules, and import-time side effects are routinely
main-thread-only (`signal.signal` raises outright off it), so moving it
would trade a once-per-container stall for a class of failure that
surfaces as an unexplained import error in production.

### `FunctionSettings` speaks Modal's current vocabulary

A bug fix, not a deprecation. Modal renamed three container-scaling
parameters in Feb 2025 and moved input concurrency into `@modal.concurrent`
in Apr 2025, and its client **raises** `DeprecationError` on the old
spellings rather than warning. `FunctionSettings` declared all four and
passed them straight through, so any app that set one of them failed to
deploy — no behaviour can have depended on that.

It now accepts `max_containers`, `min_containers`, `buffer_containers`,
`scaledown_window`, `max_concurrent_inputs` and
`target_concurrent_inputs`, applies the last two via `@modal.concurrent`
rather than passing them to `App.function()`, and translates the four
legacy names — `concurrency_limit`, `keep_warm`, `container_idle_timeout`,
`allow_concurrent_inputs` — with a warning. Validation happens in
stardag's own vocabulary too: a `target_concurrent_inputs` with no max, or
above its own max, is refused in the setting names you wrote, rather than
failing at registration with a `TypeError` naming a parameter you never
wrote.

### The scheduler moves onto the build row

Two things the reactive tick used to derive now live on the build row
itself:

- **The single-flight lease.** It rode on the deprecated global
  concurrency lock, so both the tick and the registry had to assemble a
  lock name from a build id and query `distributed_locks`. It is now
  `builds.scheduler_lease_until` / `scheduler_lease_owner` behind
  `POST`/`PUT`/`DELETE /builds/{build_id}/scheduler-lease`, and
  "is a scheduler live?" is a column comparison instead of a second
  query. Renew and release are owner-checked, so a tick whose lease
  lapsed and was taken over cannot extend or clear its successor's.
- **The wake-up flag.** A lingering tick asks "has anything changed?"
  every few seconds, and used to answer it by fetching the whole
  frontier — seven statements, one of them a window-function aggregate
  over the event log — to read a single boolean.
  `GET /builds/{build_id}/notify` reads the one row. The frontier is
  fetched only when there is something to act on.

The lease TTL is 60 s, unchanged, and is still the dead-tick recovery
window. Renewal moved from half the TTL to a third, so two consecutive
renewal failures are survivable.

**The watchdog sweep now spawns instead of running ticks inline.**
`tick_watchdog` lists the running reactive builds its app owns, spawns one
`tick` per build and returns. Three things stop being a function of how
many builds the environment happens to be running: each build's spawn cap
(that one container's timeout was divided across the sweep), whether the
sweep finished at all, and how long the last build in the list waits. A
swept build's tick still does one pass and exits — a wake-up lingers
because something just happened, a sweep looks at builds where nothing is
known to have happened.

### Compatibility

Both skew directions are correct; one of them is expensive.

- **New SDK against an old registry (< `0.3.0`).** No lease routes: the
  tick runs unleased and says so once. Duplicate ticks become possible —
  idempotent, and task starts stay arbitrated by the execution claim. The
  linger poll falls back to the frontier read it did before. That server
  also reports `scheduler_live=False` to every worker, because it reads a
  lock table this SDK no longer writes, so wake-ups spawn
  unconditionally: the pre-lease behaviour end to end, rather than a
  half-broken one.
- **New registry against old Modal apps — the direction a real
  deployment takes**, since the API upgrades before the apps that bake in
  their SDK. The new server does not read the legacy lock an old tick
  takes, so it reports `scheduler_live=False` for every completion and
  every worker spawns a tick that immediately no-ops. Correct, but it
  costs containers until each app is redeployed. **Redeploy promptly** —
  that redeploy is also what gets you the tick packing above.
- **Migration:** two nullable columns on `builds` (`b41c7d9e2f08`). No
  backfill — a lease is transient.

`DEFAULT_SERVER_VERSION` is now `0.3.0`, so `stardag self-host up` and a
plain `stardag self-host upgrade` both land there.

### Migration

Nothing to change for documented usage beyond upgrading the registry and
redeploying the apps. If you set container-scaling parameters on
`FunctionSettings` under Modal's pre-2025 names, they still work and now
warn; move to the current names at your convenience.

For a **custom `RegistryABC` implementation**, two breaking changes, both
loud:

- **`task_start_with_limits_aio` is removed.** `task_start_claim_aio`
  gains `claim: bool = True`, so the two orthogonal flags the registry's
  single `/start` endpoint carries — `claim` and `enforce_limits` — are
  reached through one method. Any direct caller migrates to
  `task_start_claim_aio(..., claim=False)`. An existing
  `task_start_claim_aio` **override must accept `claim`** or it raises
  `TypeError` the first time `RegistryConcurrencyLimiter` calls it. A
  backend that implemented only `task_start_with_limits_aio` and relied on
  its no-op default now raises `NotImplementedError` from the limiter
  instead of silently skipping enforcement.
- **The Modal worker reads `BuildNotifyResult.scheduler_live` off the
  result directly** instead of through `getattr`. Unknown still spawns —
  an older registry leaves the field `None` — but the tolerance for a
  backend answering with some other shape is gone.

Additive on the same interface: `RegistryABC` gains
`build_get_notify` / `build_get_notify_aio`,
`build_acquire_scheduler_lease_aio`, `build_renew_scheduler_lease_aio` and
`build_release_scheduler_lease_aio`, all with working defaults (delegate to
the frontier; grant), so an existing backend needs no changes and can
override for the cheap reads. `run_tick_aio` **drops its `lock_manager`
parameter** — the lease was its only use — which affects only code driving
a tick by hand.

A custom registry backend used from a packed tick should expect
**concurrent callers in one process** now, which is the constraint the
async-client note above describes.

### Also in this release

- **`require_pickle_free=True` now binds the scheduler tick, not just the
  trigger.** It was a trigger-time gate, and a tick is a writer of the
  same store: on a writable target root a build that declared it writes no
  pickles quietly left one per task anyway, the first time each was
  rehydrated. `BuildTaskStore` takes `pickle_free` and the deployed tick
  builds its store from the app's flag.
- **`--server-version latest` is resolved at deploy time**, against the
  GitHub Releases API, rather than handed to `modal.Image.from_registry`
  as a mutable tag that image caching could serve stale — and
  `self-host status` can now say which release is running. A deployment
  recorded as `latest` by an older SDK converts to a pin on its next
  upgrade.
- **A plain `stardag self-host upgrade` rolls the server version forward
  again.** It returned the recorded deployed version unconditionally, so
  only an explicit `--server-version` could ever move a deployment. It now
  deploys the newer of the recorded version and `DEFAULT_SERVER_VERSION`,
  which keeps the anti-downgrade property while letting the pin move a
  deployment that is behind.
- **`BuildTaskStore` gains `save_task_aio` / `save_tasks_aio` /
  `load_task_aio`.** The async call sites used to reach the blocking
  methods straight from the event loop. A corrupt or truncated store
  pickle also reads as a miss now, so the tick falls back to registry
  rehydration instead of raising.
- **The tick's completion log line carries `MODAL_TASK_ID`**, which is what
  makes "how well are ticks packing?" answerable at all: `modal app logs`
  has no per-container attribution, and `modal container list` names the
  app but not the function.
- **Compatible with modal 1.5.5**, which moved `FileEntryType` to
  `modal.types` and renamed `FunctionInfo` in a patch release. Handled
  with an import fallback, so the declared `modal>=1.0.0` still holds.

---

## v0.22.0 — A finished task wakes every build waiting on it

Additive for anyone using the Modal integration as documented. Reactive
builds that share tasks or concurrency limits with other builds no longer
depend on the watchdog to hear about each other; the watchdog function is
deployed on every app, unscheduled unless you ask.

**Upgrade the registry (stardag-api) and the SDK together to get the new
behaviour.** Either alone is safe and simply keeps the old one — see
Compatibility below.

### What it fixes

A reactive build has no process of its own: it moves only while a
scheduler tick runs for it, and a tick runs only because something spawned
one. Until now the only thing that did was the build's **own** Modal
worker finishing a task. Every other change that could unblock a build
reached it by luck or by the watchdog — which is off by default:

- another build's worker or tick finishing, failing, cancelling or
  retrying a task this build was waiting on;
- a resident build (`sd.build` on a laptop or in the `build` function)
  finishing a shared task;
- an operator retrying or cancelling a task in the UI or CLI;
- a named concurrency-limit slot freed by another build;
- the build itself being cancelled in the UI, while its workers ran on.

### How it works now

A wake-up is two halves, done by two parties. **The registry flags:**
every change to a task's status, on every path that writes one, flags
every other live reactive build holding that task — and, when the task
leaves `RUNNING`, the builds queued on its concurrency-limit keys.
Cancelling a build flags the build. **The scheduler spawns:** every tick,
after each pass that acted and on its way out, asks the registry for the
flagged builds nobody is serving (`POST /builds/wake-candidates`) and
spawns one tick each, on that build's own app. A resident build with Modal
workers does the same after each result.

The registry hands each build out once per ~2-minute window, so twenty
schedulers asking at once produce one tick per flagged build, not twenty.
There is no "which builds share a task with the caller" in the question —
the flag already encodes relevance — so every tick is a bounded
mini-watchdog for its environment, for free. The full model is on the new
[Orchestration on Modal](https://docs.stardag.com/concepts/modal-orchestration/)
page.

What still needs the watchdog (or a manual tick): a change made while
**nothing** on the deployment is ticking by something without a Modal
client — the UI, a laptop-only build — and a worker that died without
reporting, whose claim expires with nothing to notice. `tick_watchdog` is
now deployed on every app so that sweep is one click away; set
`watchdog_period_minutes` only if you want it on a timer.

### Compatibility

Both skew directions degrade to the previous behaviour, never to a broken
one:

- **Old SDK against the new registry.** The registry flags builds; nobody
  drains them, so cross-build waits end at the watchdog as before. `notify`
  returns the same fields it did. Registrations without `limit_keys` leave
  any recorded keys alone.
- **New SDK against an old registry.** `wake-candidates` is refused (a 405
  — the path partial-matches `GET /builds/{build_id}` — or a missing-route
  404); the SDK disables the drain for the process, logs once at DEBUG,
  and the watchdog covers it as before. The bulk-registration payload's
  `limit_keys` is ignored by an older server, and `notify?can_spawn=false`
  is an unknown query parameter it ignores too.
- **Migration:** one nullable column, `builds.tick_requested_at`
  (`97ce4e3cbf32`). No backfill, no downtime.

### Migration

Nothing to change for documented usage. Two notes for the internals:

- **`TickConfig.spawn_successor_tick(build_id)` is now
  `TickConfig.spawn_tick(build_id, app_name)`.** One callable serves the
  exit hand-off and the cross-build drain. Only code driving
  `run_tick_aio` by hand is affected; the Modal integration supplies it.
- **`TaskExecutorABC` gains `can_spawn_scheduler_ticks()` /
  `spawn_scheduler_tick()`** (defaults: `False` / raise). Implement them on
  a custom executor that can reach a deployed `tick` if you want resident
  builds using it to wake reactive neighbours.
- **`build_trigger(reactive=True)` no longer warns** when no watchdog
  period is configured.

### Docs

`concepts/build-execution.md` is rewritten top-down and covers only what
holds for any executor; the Modal model — detached execution, resident vs
reactive, wake-ups, the watchdog — is on the new
`concepts/modal-orchestration.md`; the Modal how-to's reactive section is
consolidated around configuration.

---

## v0.21.0 — One scheduler tick per build, not one per finished task

Additive for anyone using the Modal integration as documented. The
behaviour change is that a finishing worker now **skips spawning a
scheduler tick when the registry says one is already live** — fewer
containers, same scheduling.

**Upgrade the registry (stardag-api) too, or you get the old behaviour.**
The "is a scheduler live?" answer comes from the server. An older registry
does not send it, the SDK reads that as "unknown", and every wake-up spawns
a tick exactly as before — correct, just not cheaper. Nothing breaks either
way, and the two can be upgraded in any order.

### What it fixes

On a build whose tasks are short relative to a tick container's startup,
every completion used to spawn a tick that did nothing. The resident
scheduler's own linger loop did all the work; each spawned tick started
after it, found the lease held or the build already terminal, and exited.

Measured end-to-end on a 7-task build, before and after, same DAG and same
registry:

|                  | before                        | after                         |
| ---------------- | ----------------------------- | ----------------------------- |
| Tick invocations | **8**                         | **1**                         |
| Doing the work   | 1 (`iterations=7, spawned=7`) | 1 (`iterations=7, spawned=7`) |
| Doing nothing    | **7**                         | **0**                         |

Both numbers are from a live run, not an estimate.

### The correctness fix underneath it

Skipping the spawn is only safe if a live scheduler cannot exit past a
wake-up it has not seen — and the old exit path could. Nothing re-read the
wake-up flag between the linger loop's final poll and the release of the
scheduler lease, so a flag set in that window was served by nobody until
the next completion or the watchdog. With the last task in flight there may
be no next completion.

A tick now re-reads the flag once **before** releasing the lease (set →
keep the lease and re-act) and once **after** (set → spawn a successor
tick). This closes the release window; it is not crash recovery — a tick
that clears the flag and then dies still leaves that wake-up to the next
completion or the watchdog, as before.

Two new `TickSummary` counters, `linger_extended` and `successor_spawned`,
report each half. Both are normally zero: the window they cover is rare by
construction.

### Migration

Nothing to change. Two notes if you have written against the internals:

- **`RegistryABC.build_notify` now returns `BuildNotifyResult`** instead of
  `None`. A custom backend that overrides it and returns `None` keeps
  working — that reads as "scheduler state unknown", which spawns.
- **A custom tick runner** (anything calling `run_tick_aio` directly rather
  than through the Modal integration) should pass
  `TickConfig.spawn_successor_tick` if its workers can skip spawning. The
  two halves belong together: the worker decides on what the registry says,
  while handing off on the way out belongs to whoever holds the lease. It
  warns once per process if the lease is taken without one.

### Also in this release

- **`with_stardag_on_image` no longer pins a Modal image to a stale PyPI
  release when stardag is installed editable.** The choice between shipping
  the working tree and installing the pinned release was inferred from the
  version string, but an editable install's recorded version is frozen at
  install time — a checkout installed at v0.17.0 keeps reporting `0.17.0`
  while its source moves on. The image was then pinned to a real release
  older than the code being serialized into it, and every container died at
  hydration with `ModuleNotFoundError` for a stardag module. It now asks the
  installer whether this is a working tree.

  If you deploy from a stardag checkout and see this, note that a plain
  `uv sync` does not refresh the recorded version;
  `uv sync --reinstall-package stardag` does.

- **The reactive scheduler no longer logs an ERROR for a task-store miss it
  recovers from.** Declaring `task_modules` _is_ the opt-in to pickle
  elision, so on the recommended configuration every lookup missed by
  design and a healthy build emitted one error per task. The miss is now
  DEBUG.

---

## v0.20.1 — A callable your containers cannot import is now refused at deploy

Nearly additive. The one behaviour change: `StardagApp(...)` raises
`SerializedCallablePlacementError` for a callable defined in the file you
deploy. Such an app deployed cleanly before, and then failed in its
containers — so nothing that worked stops working.

**If you define `container_setup`, `worker_selector`, `limit_key_selector`,
a custom `build_function` or a custom `run_function` directly in the file you
pass to `stardag modal deploy`, move it into an importable module.** That
app is already broken; this release tells you so at the point you write it
instead of minutes later, in a container, in a function you were not
watching.

```python
# my_app/routing.py — a module in your package, added to the image with
# add_local_python_source(...)
def worker_selector(task):
    return "gpu" if task.get_name() == "TrainModel" else "default"


# my_app/app.py — the file you deploy
from my_app.routing import worker_selector  # imported, not defined here

app = StardagApp(
    "my-app",
    worker_selector=worker_selector,
    builder_settings=FunctionSettings(image=image),
    worker_settings={"default": FunctionSettings(image=image)},
)
```

### What went wrong

`finalize()` registers every function with `serialized=True`, so a container
receives a pickled closure rather than importing the module your app was
declared in. Cloudpickle stores a module-level callable — or the _class_ of
a callable instance, such as a `Builder` or `Runner` subclass — as a
reference to its defining module, and the container resolves that reference
by importing the module by name.

`stardag modal deploy path/to/app.py` loads that file under a module name
taken from the file name. A `def` written in `app.py` therefore pickles as
`app.<name>`, and `app` is a name that exists only in the process that ran
the deploy:

```
ModuleNotFoundError: No module named 'app'
modal.exception.DeserializationError: Deserialization failed because the
'app' module is not available in the remote environment.
```

Three things made this hard to catch. Every deploy-time signal is green —
the deploy succeeds and prints the full function list, and the `StardagApp`
object really is correctly wired in the deploying process. The damage is
partial: `build` and `worker_*` usually survive, because their closures
reach your package's modules anyway, while the scheduled reactive functions
do not — so an app can look healthy with its scheduler dead. And the rule is
a property of the deploy CLI, not of your app: nothing in your own code says
"this file will be imported under the name `app`".

### What is not rejected

Lambdas and closures written in the entry point, and anything defined in
`__main__`, are left alone. Cloudpickle cannot look those up by name, so it
serialises the code object by value and no import is needed in the container.
They work today and continue to. A `functools.partial` or a bound method is
itself written by value but carries a reference to what it wraps, so the
check looks through both.

The check is best-effort in the same way the existing `container_setup` arity
check is: a callable it cannot introspect is let through rather than refused
on a guess.

### Docs

The placement rule was previously stated in exactly one place — the
`ContainerSetup` docstring — which read as though it were specific to that
hook, when all five callables carry it identically. It now appears on every
one of them, and the Modal how-to gains a section, [Where to define what you
pass to
`StardagApp`](https://stardag-dev.github.io/stardag/how-to/integrate-modal/#where-to-define-what-you-pass-to-stardagapp),
that states the deploy CLI's import naming explicitly.

---

## v0.20.0 — Container setup you can actually rely on, in every Modal container

Additive. Nothing to migrate: an app that does not pass `container_setup`
behaves exactly as before.

**If your Modal app has setup code that must run before anything else —
credentials written to disk, your own log formatter, an environment check —
move it to `container_setup`.** It may not be running where you think it is.

```python
# my_app/setup.py — an importable module, not the deploy script
def container_setup() -> None:
    configure_logging()
    write_credentials()


# my_app/app.py
app = StardagApp(
    "my-app",
    container_setup=container_setup,
    builder_settings=FunctionSettings(image=image),
    worker_settings={"default": FunctionSettings(image=image)},
)
```

### Why it was needed

`StardagApp.finalize()` registers every function with `serialized=True`. A
container therefore unpickles a closure rather than importing the module your
app was declared in, and which of your modules get imported is decided by what
each function's closure happens to reference.

That worked out for two of the five. `build` closes over your `build_function`
and `worker_*` over your `run_function`, so those modules are imported and
their module-level code runs — the behaviour `StardagApp.__init__` documents
and that apps have relied on. The other three were never covered. A
`bootstrap` container closes over the app name, the task-module patterns and
two booleans — nothing of yours, so nothing pulls in the module your setup
lives in. (Its root tasks arrive by value, so unpickling them does import
_their_ modules; that is not the same thing, and is no help if your setup
lives anywhere else.) A `tick` or `tick_watchdog` container imports your code
only as a side effect — of a `worker_selector` or `limit_key_selector` if you
passed one, and of whatever the expanded `task_modules` pull in.

The failure mode this produces is a quiet one. Setup that plainly works —
because you see it working in your workers — is simply absent from the
containers that drive a reactive build, and the first symptom is somewhere
else entirely. It was reported by a deployed app whose object-store
credentials are prepared by exactly such a routine: its reactive builds failed
in `bootstrap`, at the first completion check of discovery, with a storage
error that said nothing about setup.

`container_setup` turns that accident into a contract. It runs at the top of
all five functions, so where your setup runs is no longer a property of your
import graph.

### Semantics worth knowing

- **Once per container, not once per input.** A worker serves many tasks and a
  tick container may be reused. The guard lives in stardag so you do not have
  to write one.
- **A hook that raises propagates, and is retried on the next input.** It is
  deliberately not remembered as done on failure — the alternative is a
  container whose remaining inputs run silently un-set-up. A hook that fails
  deterministically fails every input, loudly.
- **It runs before stardag's own logging default**, a plain
  `logging.basicConfig(level=INFO)`. `basicConfig` no-ops once the root logger
  has handlers, so a hook that configures root logging wins and an app that
  does not still gets the default. A hook that configures a _non-root_ logger
  will still see stardag add a root `StreamHandler`.
- **Define it in an importable module.** Like `worker_selector`, it is pickled
  by reference, so its defining module must be importable inside the container
  — part of the source you add via `add_local_python_source(...)`, not a loose
  deploy script. That is also what makes module-level code in the hook's own
  module run in every container.

### How it relates to a custom `Builder` or `Runner`

It does not replace them, and they do not replace it. The three hooks have
different scopes and are meant to be used together:

| Hook                   | Scope         | Runs                                                            | For                                                                                                |
| ---------------------- | ------------- | --------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `container_setup()`    | the container | once per container, before anything else, in all five functions | credentials, logging, environment checks — nothing build- or task-specific (it takes no arguments) |
| `Builder.setup(tasks)` | one build     | once per `build` invocation, in the `build` container only      | preparation that depends on the roots being built                                                  |
| `Runner.setup(task)`   | one task      | before every input a worker container serves                    | preparation that depends on that task                                                              |

For the reactive functions there is nothing to weigh up: a `tick`, `bootstrap`
or `tick_watchdog` container contains no `Builder` and no `Runner`, so
`container_setup` is the only hook that reaches them. In the other direction,
moving per-task work into `container_setup` would run it once and then never
again for the rest of that container's inputs.

See [Integrate with Modal](https://stardag-dev.github.io/stardag/how-to/integrate-modal/)
for the full section.

### Also: worker routing is checked at deploy

An app with **no `"default"` worker and no `worker_selector`** now fails
`finalize()` instead of deploying. Every task would route to a
`worker_default` function the app does not deploy, so nothing would have
worked; previously it deployed cleanly and failed at the first task. This is
scoped to the no-selector case — an app that declares a selector may omit
`"default"` and route everything to its own tiers, which works today and
keeps working.

The softer case gets a warning instead.

`finalize()` now warns when an app declares several `worker_settings` but no
`worker_selector`. Every task then routes to `"default"`, so the other tiers
are deployed and never reached — and nothing looks wrong, because the build
succeeds, just entirely on the wrong worker. The warning names the unreachable
workers, and passing a selector explicitly — even one that always returns
`"default"` — silences it.

Per-trigger overrides (`build_spawn`/`build_trigger(worker_selector=...)`)
remain a valid way to route a _resident_ build. Reactive builds reject them,
because later ticks (worker wake-ups, watchdog sweeps) could not honour them,
which is why the app-level selector is what the warning points at.

---

## v0.19.1 — A user package named `modal` no longer breaks target resolution

No API changes, nothing to migrate.

**If you have a package or module of your own named `modal` (or `boto3`),
upgrade.** On `0.19.0` that could make `get_file_target` and
`get_directory_target` fail at import — in a service that never used Modal or
S3 — with

```
AttributeError: module 'modal' has no attribute 'exception'
```

Here is the whole shape of it, because the interesting part is how ordinary
each half is.

A deployment launched its entrypoint as a script path — `python
pkg/service/main.py` rather than `python -m pkg.service.main`. CPython puts
that script's own directory on `sys.path[0]`, and that directory happened to
contain a first-party `modal/` subpackage. From then on every `import modal`
anywhere in the process resolved to it, stardag's included. Note this does
not raise: the import _succeeds_ and hands back the wrong module, so nothing
notices until something touches an attribute.

What made it stardag's problem is the target factory. It imports the optional
`stardag.integration.*` backends to find out which URI prefixes it can serve,
and guarded those imports against the backend not being _installed_ —
`ImportError` — and nothing else. A shadowed `modal` is not an `ImportError`.
So the `AttributeError` came up through the factory and took **every** prefix
with it, plain local paths included. The service could not build a target at
all, because of a backend it never asked for. It had simply never imported
`stardag.integration.modal` before; `0.19.0` reaches it to register
`modalvol://`, which is why a long-latent name collision surfaced as a
version bump.

Both halves are fixed. The Modal integration no longer reaches
`modal.exception` through the parent package, so a shadowed or partial modal
now fails as a plain `ImportError` — accurate, and catchable by everything
that already guards these imports. And the factory's guards catch and log an
unexpected failure rather than only a missing dependency: that integration's
prefix drops out of the mapping, asking for it afterwards gives the ordinary
"unsupported prefix" error, and a warning names the cause. A genuinely absent
optional dependency stays silent, as before, so the warning means something
when you see it.

### Recognising this in your own code

The generalisable part has nothing to do with modal. When a local package
shadows an installed distribution, `import x` **succeeds** — it just returns
the wrong module. So there is no `ImportError` anywhere, nothing fails at
import time, and the first symptom is an `AttributeError` at whatever line
first touches the real package's API. That line is usually deep inside a
library, so the traceback blames the dependency, and CPython's message for a
missing module attribute is often identical to what the real package's own
`__getattr__` would have produced.

If you are staring at an `AttributeError` on a dependency that makes no
sense, check what you actually imported:

```python
import x
print(x.__file__, getattr(x, "__version__", None))
```

A path outside `site-packages` is the answer. The usual cause is running an
entrypoint as a script path (`python pkg/service/main.py`), which puts that
script's own directory on `sys.path[0]` — so any sibling module or package
of your entrypoint can shadow any installed distribution. `python -m
pkg.service.main` does not do this.

Worth saying plainly: the old attribute form worked on every modal release
stardag supports. No modal version is implicated — it was the name collision
that exposed the assumption.

## v0.19.0 — A task can survive being interrupted

Modal takes containers away. It reclaims preemptible instances, and it kills
a function that hits its timeout. Neither means the task was wrong — but
until now the SDK had no way to say so, and the way you would naturally
write the handler made things worse.

To checkpoint, you catch the interruption. Do that and re-raise anything
derived from `Exception` — a `RuntimeError`, say — and stardag recorded a
permanent failure and, under `FAIL_FAST`, killed the build. The same task
with a bare `raise` was restarted and succeeded. One keyword apart, and
nothing warned you.

**The rule is now: the task decides whether it is resumable.**

```python
import stardag as sd
from stardag.integration.modal import MODAL_INTERRUPTIONS


class TrainModel(sd.TargetTask[sd.DirectoryTarget]):
    def target(self) -> sd.DirectoryTarget:
        return sd.get_directory_target(sd.get_default_relpath(self))

    def run(self):
        directory = self.target()
        checkpoint = directory / "checkpoint.json"
        try:
            train(resume_from=checkpoint)
        except MODAL_INTERRUPTIONS:        # preemption OR the function timeout
            save_checkpoint(checkpoint)
            raise sd.ResumableInterruption("checkpointed") from None
        directory.mark_done()
```

`sd.ResumableInterruption` is the only way a task gets resumed. An
interruption you let propagate stays a failure, retried under the ordinary
`TickConfig.max_attempts` — which is the right answer for both things an
uncaught interruption can mean: the task hung, or its worker's `timeout` is
too small. So there is **no configuration** deciding whether a timeout was
"expected". The task answers that by raising, or by not raising.

Resumption is bounded by the new `TickConfig.max_interruptions` (default
20), a budget separate from `max_attempts`. It has to be separate: a trainer
designed to be killed and resumed would otherwise exhaust a budget meant for
genuine failures and fail the build for the one reason it was built to
survive.

**Catch `MODAL_INTERRUPTIONS`, never `BaseException`.** It is exactly
`KeyboardInterrupt` (preemption) and `modal.exception.InputCancellation`
(the timeout). A blanket catch sweeps up ordinary bugs — a `NameError` is a
`BaseException` too — and answering one with "resume me" runs a
deterministic failure until the budget is gone. `except KeyboardInterrupt:`
is wrong in the other direction: `InputCancellation` is not a subclass of
it, so that handler does nothing at all on a timeout.

**The checkpoint must not be the task's result.** `DirectoryTarget`
completion is a `._DONE` flag written by `mark_done()`, so a checkpoint
written inside the directory sits beside the result without being mistaken
for one.

Note the base class: `sd.TargetTask[sd.DirectoryTarget]`, not `sd.Task`.
`Task` picks your target from its serializer and types `target()`
accordingly, so returning a bare `DirectoryTarget` from it does not
typecheck; `TargetTask` is the base for a task that owns its target.

### What you will see

The task cycles RUNNING → INTERRUPTED → RUNNING and finishes COMPLETED.
`INTERRUPTED` is a new task status — non-terminal, holds no execution claim,
and rendered in the UI as its own thing rather than as a failure. It does
not spend an attempt: a task resumed three times still reports
`attempt_count == 1`.

### Scope

**Reactive builds only.** `sd.build` / `build_aio` have no resumption path —
a timed-out execution fails the task there, as it always did, because only a
scheduler tick can respawn one.

**Requires a Registry API serving `POST /builds/{id}/tasks/{id}/interrupt`.**
Against an older server the SDK logs a warning and records nothing, which is
exactly its behaviour before this existed — a version skew degrades to the
old recovery path, never to a failed build. Deploy the server before
upgrading the SDK, as usual.

### Also

`FunctionSettings` gains **`nonpreemptible`** (the direct answer to "this
task must not be preempted" — 3x CPU/memory price, no GPU support) and
**`startup_timeout`**.

An interruption is now reported by the worker inside the grace window the
platform allows, rather than being inferred later by a scheduler probing a
corpse. That releases the execution claim and its concurrency-limit slots
immediately and wakes the scheduler directly — so recovery no longer depends
on having configured the watchdog.

---

## v0.18.0 — Builds collaborate, and triggering got fast

Reactive scheduling worked until something went wrong. Then a build sat at
RUNNING forever with no way to ask why, and the usual answer — a task in
_another_ build holding an execution claim nobody would ever release — was
invisible from anywhere in the product.

This release closes that loop, and makes triggering roughly ten times
faster on the way.

**Triggering discovers the DAG inside Modal.** A reactive trigger now
spawns a `bootstrap` function that walks the DAG, registers it, persists the
task objects and only then arms the build and spawns the first tick.
Discovery means one target existence check per task; from your laptop
against a `modalvol://` root each is a rate-limited Volume API call, while
inside Modal the volume is a mounted filesystem. A 127-task trigger went
from 64s — most of it rate-limit backoff — to 6.6s. It also means a
reactive trigger needs **registry credentials only**, with no target-root
access at all.

**Execution claims expire.** `Task.latest_status == RUNNING` _is_ the claim,
and it recorded no liveness evidence a third party could evaluate — so an
orchestrator that died wedged its tasks permanently. Claims now carry an
expiry, granted at start and derived from the executor's own timeout, and
both the claim check and the concurrency-limit count honour it.

**Builds collaborate instead of owning tasks.** A build is a request for a
set of root tasks to be materialised, not an owner of the tasks that
materialise them. The execution claim is the only thing coordinating across
builds; which build completes a task is otherwise irrelevant.

Two things follow, and both were previously wrong:

_A build's plan holds every dependency that was not complete when it was
discovered._ Discovery walks `requires()`, but dependency edges also come
from tasks that yielded them dynamically in some earlier build, and those
edges outlive it. A build could therefore be gated by an upstream it never
registered — which nothing could ever run, since the only thing that would
produce it was the task being gated. Registration now closes the plan over
every recorded edge, pruning at complete tasks.

_A shared task another build cancelled is still this build's to run._ When a
fail-fast build cancels the tasks it started, it correctly releases those
claims — but the tasks were left `CANCELLED`, which is not schedulable, so
every other build sharing the dependency died with it. One build's fail-fast
is now just that: one build's. Any build with the task in its plan resets it
and runs it, bounded by the per-task retry budget.

**A build that still cannot progress says why.** The frontier names the
tasks holding it up, their status and how long they have been in it.

**Operational surface.** New `stardag builds` and `stardag tasks` CLI groups:
list builds by status/idleness/app, list the tasks holding claims, and clean
up abandoned builds in bulk with a dry run that is the same query the reaper
acts on. Scheduler ticks record what they decided, per build.

**Reactive scheduling is more concurrent.** Ticks fan out with bounded
concurrency instead of spawning serially, discovery runs concurrently, and
the per-pass spawn cap is derived from the tick container's own timeout.
Tasks get a retry policy for failures the backend cannot retry itself.

**The SDK identifies itself.** Every request carries
`X-Stardag-SDK-Version`, and a registry that requires a newer SDK answers
`426` with a message naming both versions and the upgrade command, instead
of a confusing 404 or 422.

---

### Upgrade order

**Upgrade your registry first.** This SDK uses endpoints and fields added in
the same release (claim expiry, the frontier's blocker reporting, tick
summaries, bulk cancel, attempt counts). Against an older registry those
calls fail. The registry ships four migrations, two of which backfill data —
build status, and claim expiry — see [CHANGELOG.md](CHANGELOG.md).

One thing to check before upgrading a registry with long-running work: the
claim-expiry backfill stamps existing RUNNING tasks with
`latest_status_at + <default TTL>` (7 days). A task that has been RUNNING
longer than that gets an expiry already in the past, so the next tick treats
its claim as lapsed and may recover it. That is the intended healing for a
genuinely wedged task; run this first if you want to know what it will touch:

```sql
SELECT count(*) FROM tasks
WHERE latest_status = 'running'
  AND latest_status_at < now() - interval '7 days';
```

### Migration guide

**Reactive triggers now need registry credentials in your Modal
environment**, because discovery runs there rather than on the triggering
machine. `StardagApp` injects them from the `stardag-api-key` secret by
default. To keep discovery local — for a target root only your machine can
reach, say — pass `reactive_discovery="local"`.

**Declaring `task_modules` is now what enables pickle-free ticks.**
Inference still happens, but it is observation-only: an SDK upgrade never
starts eliding pickles on its own. Nothing breaks if you do not declare —
ticks keep reading the build task store exactly as before. To opt in:

```python
app = StardagApp(
    "my-app",
    task_modules=["my_pkg.tasks.*", "my_pkg.pipelines.*"],
    ...
)
```

**A build's task set now includes upstreams it did not register.** Because
the plan is closed over every recorded dependency edge, a task another build
is running — or one it cancelled — appears in your build's own
`actionable`/`running` and in its DAG view as a primary node rather than as
greyed-out context. `upstream_depth` in the graph view therefore reveals
only _complete_ upstreams; incomplete ones are already in the build. Nothing
to change on your side, but the counts and the view will look different.

**The watchdog sweep is scoped to the app that owns each build.** It used to
page every RUNNING build and filter client-side, which meant an environment
with more stale builds than the sweep's page budget could starve the
watchdog of the builds it exists to find. The cost is that an app deployed
**without** `watchdog_period_minutes` no longer gets incidental coverage
from another app's watchdog. Set it on every app you want swept.

**`stardag builds list --older-than` implies `--status running`.** Idleness
only means anything for a build that has not finished; a completed build has
no activity by definition and always will, so including terminal builds
filled a staleness listing with history sorted oldest-first. Pairing
`--older-than` with any other status is rejected.

**Custom `RegistryABC` implementations may need updating.** The
compatibility shims for registry backends that predate recent keyword
arguments have been removed, and `build_list_running` is now expressed in
terms of `build_list` with server-side filtering. If you have your own
`RegistryABC` subclass, check `build_list_running`'s signature. If you use
the shipped `APIRegistry` — which is almost certainly the case — nothing
changes.

---

## v0.17.0 — stardag ships its type information (PEP 561)

The published distribution now includes a
[PEP 561](https://peps.python.org/pep-0561/) `py.typed` marker, so type
checkers honour stardag's inline annotations instead of discarding them.
There are no API or runtime changes.

**What this means if you use mypy.** Without the marker, mypy ignored
stardag's annotations altogether:

```
error: Skipping analyzing "stardag": module is installed, but missing
library stubs or py.typed marker  [import-untyped]
```

Every stardag symbol was `Any`, so mistakes in your own code — a wrong
argument type, a misspelled attribute on a `Task` — passed silently. After
upgrading they are checked, so **a mypy run that was green may now report
new errors**. Those errors were always there; they were just invisible.

Two workarounds you may have in place become unnecessary, and will be
reported as unused once `warn_unused_ignores` is on:

```python
from stardag import Task  # type: ignore[import-untyped]  # <- remove
```

```toml
[[tool.mypy.overrides]]           # <- remove
module = ["stardag.*"]
ignore_missing_imports = true
```

**If you use pyright**, nothing changes in practice — it already resolved
stardag's types from the installed package. Strict mode simply stops
emitting `reportMissingTypeStubs: Stub file not found for "stardag"`.

---

## v0.16.1 — Self-host: shared-workspace default + API-key secret safety

Two `stardag self-host` fixes:

- The setup now defaults to creating a **shared** Stardag workspace named
  after your Modal workspace (with you as owner), and wires the API key,
  target root, and local profile to it. Modal's token lookup can't
  distinguish a personal from a team/org workspace, so this is now an
  explicit, shared-by-default choice — use `--no-primary-workspace` for
  solo/individual use, or `--primary-workspace NAME` to name it.
- `connect`/`up` no longer silently overwrite an existing `stardag-api-key`
  Modal secret in your execution environment (which would repoint DAG
  execution there, possibly away from another registry). You're warned and
  must confirm — a typed phrase interactively, or `--overwrite-api-key-secret`
  under `--yes`.

CLI-only; no server image change. Upgrade in place with
`stardag self-host upgrade`.

---

## v0.16.0 — Self-host: no Python pin, cleaner defaults

The prebuilt `self-host` deploy no longer needs its interpreter to match
the server image — run it under any supported Python (≥ 3.10), no
`--python 3.12` pin:

```bash
uvx --from "stardag[selfhost]" stardag self-host up
```

Under the hood the Modal `web`/`migrate` functions are now defined
by-reference and imported inside the server image, so nothing is
cloudpickled by the client ([#196](https://github.com/stardag-dev/stardag/issues/196)).
The default prebuilt image is now `server-v0.1.1` (fixes the settings
footer that read "vdev"). `--from-source` is unchanged.

No breaking changes; upgrade in place with `stardag self-host upgrade`.

---

## v0.15.0 — Self-host the Stardag service on Modal

You can now run your own private Stardag service (Registry API + web UI)
on [Modal](https://modal.com) with a single command — database on
[Neon](https://neon.com), free-tier friendly, no AWS or Docker required:

```bash
uvx --python 3.12 --from "stardag[selfhost]" stardag self-host up
# → prompts for a Neon API key and an admin account, then prints your UI URL
uvx --python 3.12 --from "stardag[selfhost]" stardag self-host upgrade  # migrate + redeploy
```

(The `--python 3.12` pin matches the prebuilt server image's interpreter,
required for the default prebuilt deploy; see the guide for details.)

Alongside it, a new **local authentication mode**: the self-hosted API
manages email/password accounts directly (no external identity
provider). `stardag auth login` detects it automatically and prompts for
credentials instead of opening a browser.

No breaking changes and no migration required: OIDC remains the default
auth mode, and all existing configurations behave exactly as before. New
optional extra: `pip install "stardag[selfhost]"` (pulls in `modal` and
`cryptography`).

See the [Self-host on Modal guide](https://docs.stardag.com/how-to/self-host-modal/)
for the full quickstart, including both auth modes.

---

## v0.14.0 — Exactly-once task execution by default (execution claims)

Two concurrent builds that both see a task as PENDING could previously
both execute it. As of v0.14.0 every task start carries an atomic
**execution claim** — evaluated inside the registry's start transaction,
at no extra roundtrip — so at most one execution can win a task, across
builds, processes, retries and restarts. Run `pip install -U stardag`.

Claims are **on by default** wherever a registry with claim support is
configured and the execution is probeable (detached Modal executions, in
both resident builds and reactive ticks). A losing claimant does not
fail — it resolves:

- **Re-attaches** to the winner's live execution and awaits its result.
- **Self-heals** a completion the winner already produced (target
  existence is ground truth, with eventual-consistency retries).
- Records a **provably dead** winner (a FAILED liveness probe,
  corroborated by a second delayed probe) and re-claims.
- **Waits with backoff** for a winner that exposes no probeable ref,
  bounded by `ClaimConfig.wait_timeout_seconds` (default 300s;
  `0` means "claim, but don't wait if held"). A timeout fails only the
  waiting build — never the winner's env-global status.

Control:

```python
from stardag.build import build, ClaimConfig

build(task)                    # claim=None (default): claim probeable executions
build(task, claim=True)        # force claiming (ref-less losers wait)
build(task, claim=False)       # disable
build(task, claim_config=ClaimConfig(wait_timeout_seconds=60.0))
```

Reactive scheduler ticks claim via `TickConfig.claim` (default `True`).
Older registry servers and custom registry backends without claim
support **degrade gracefully** to the previous behavior (duplicate
executions remain safe — idempotent re-execution and sticky
completion — just wasteful). Custom arbitration backends implement
`RegistryABC.task_start_claim_aio` (returning `StartClaimResult`), which
keeps claim, status and completion arbitration in one backend.

### `GlobalLockConfig` is deprecated

The lease-based global concurrency lock predates claims and is now
deprecated (a `DeprecationWarning` is emitted when it is enabled):

```python
# Before (deprecated)
build(task, global_lock_config=GlobalLockConfig(enabled=True))

# After — nothing: claims are on by default for probeable executions
build(task)
```

The lock remains functional for the one case claims don't cover:
executions **without probeable liveness** (e.g. local executors shared
across machines), where its TTL lease recovers from a crashed holder.
For long-running tasks the engine now **renews held locks in the
background**, fixing the previous silent expiry of the 60s lease. The
`GlobalConcurrencyLockManager` protocol is unchanged (it also backs the
reactive scheduler lease and remains the registry-less escape hatch).

## v0.13.0 — Strict polymorphic fields: also enforced on load

Follow-up to v0.12.0. A _strict_ polymorphic field — a bare concrete
annotation like `dep: MyTask` (no `SubClass[...]`) — means exactly `MyTask`.
v0.12.0 rejected a subclass **instance** assigned to such a field; v0.13.0
closes the remaining gap on the **deserialize path**. Run `pip install -U stardag`.

Previously, validating serialized data (e.g. via `model_validate` /
registry rehydration) with a subclass payload at a strict field silently
coerced it into the base type, dropping the subclass's parameters. Now an
input dict whose `__namespace`/`__name` discriminator names anything other
than the exact strict type raises `StrictPolymorphicTypeError`:

```python
class Parent(sd.Task[int]):
    dep: MyTask                                    # strict: exactly MyTask

Parent.model_validate({"dep": exact_MyTask_dump})       # OK
Parent.model_validate({"dep": {"a": 1}})                # OK (plain dict → exact type)
Parent.model_validate({"dep": child_of_MyTask_dump})    # StrictPolymorphicTypeError
```

> **⚠️ May surface latent bugs as errors.** Data that a **pre-0.12.0**
> version already truncated into a strict field now fails loudly on load
> instead of loading the degraded base type. This is the correct "fail loud
> on corrupt data" behavior. If the field is meant to hold subclasses,
> annotate it polymorphically:
>
> ```python
> dep: sd.SubClass[MyTask]
> ```

Exact-type payloads, plain dicts without a discriminator, and any field
already using `sd.SubClass[...]` / `sd.TaskLoads[...]` are unaffected.

## v0.12.0 — Stricter polymorphic field validation

Task fields that hold other tasks (or any `PolymorphicRoot`) must use a
polymorphic wrapper — `sd.SubClass[...]` or `sd.TaskLoads[...]` — so that the
concrete subclass and all of its parameters round-trip through serialization.
This release turns two long-standing silent-data-loss traps around bare
task-typed annotations into explicit, up-front errors. Pure bug fix — but
because it replaces silent corruption with a raised error, code that was
already (silently) corrupting will now fail loudly. Run `pip install -U stardag`.

> **⚠️ May surface latent bugs as errors.** If your task defines a field with
> a _bare_ task/polymorphic annotation, you will now get an error instead of
> silently losing data. The fix is to wrap the annotation. Both cases below
> were already broken before this release (dropped parameters, colliding task
> ids, load failures) — the error just makes that visible.

**1. Bare _abstract_ base annotations are rejected at class-definition time.**
A field annotated with an abstract base — `dep: BaseTask`, `deps: list[Task[int]]`,
`dep: TargetTask`, etc. — now raises `NakedPolymorphicFieldError` when the class
is defined:

```python
# Before (silently dropped subclass params, crashed on load):
class MyTask(sd.Task[int]):
    dep: sd.Task[int]

# After — wrap it:
class MyTask(sd.Task[int]):
    dep: sd.SubClass[sd.Task[int]]     # keeps the concrete subclass
    # or, if you consume the dependency's loaded output:
    dep_value: sd.TaskLoads[int]
```

**2. Bare _concrete_ base annotations are now strict (exact-type).**
A bare concrete annotation (`dep: MyTask`, without `SubClass[...]`) is a
_strict_ field meaning exactly `MyTask`. Passing a **subclass instance** now
raises `StrictPolymorphicTypeError` at construction, instead of silently
dropping the subclass's extra parameters (which also collapsed distinct values
to the same task id):

```python
class Parent(sd.Task[int]):
    dep: MyTask                        # strict: exactly MyTask

Parent(dep=MyTask(...))                # OK
Parent(dep=ChildOfMyTask(...))         # StrictPolymorphicTypeError

# To accept subclasses, wrap it:
class Parent(sd.Task[int]):
    dep: sd.SubClass[MyTask]
```

Passing an exact-type instance, and any field already using `sd.SubClass[...]`
or `sd.TaskLoads[...]`, are unaffected.

## v0.11.0 — Reactive build metadata in the registry

Reactive scheduling now keeps its marker/owner/tick-config in the registry
instead of a `meta.json` on the target root. This makes re-triggering work
on immutable/append-only target roots, lets a re-trigger update
`tick_kwargs`, and gives the server a real "RUNNING reactive builds owned by
app X" query. Requires a matching registry server (an older server fails the
reactive trigger with a clear error). Run `pip install -U stardag` and
**redeploy your Modal app**.

> **⚠️ Breaking for in-flight reactive builds — re-trigger them.** The
> scheduler tick now reads the "this build is reactively scheduled" marker
> **only** from the registry. A reactive build that was already in flight
> when you upgrade has no registry marker (its marker lived in the old
> target-root `meta.json`, which is no longer read), so **its ticks will
> silently no-op and the build stalls — with no error**. This affects only
> builds spanning the upgrade.
>
> **Action:** after upgrading and redeploying, re-trigger any reactive build
> that was running across the upgrade:
>
> ```python
> app.build_trigger(root_tasks, build_id=<existing_build_id>, reactive=True)
> ```
>
> A re-trigger resumes the build, re-persists its task objects under the new
> code, and writes the registry marker — after which ticks drive it normally.
> New reactive builds triggered on this version are unaffected.

- **Re-triggering updates `tick_kwargs`; a bare re-trigger preserves them.**
  Because the config now lives in the (mutable) registry, a re-trigger that
  passes `tick_kwargs` updates the scheduling config for all subsequent
  ticks; a re-trigger with no explicit `tick_kwargs` leaves the stored
  config untouched (it is not reset to defaults).

- **Task store is pickle-only.** The per-build task store on the target root
  now holds only the pickled task _objects_ (write-once, so it is compatible
  with immutable/append-only roots); the orchestration metadata moved to the
  registry.

This release also ships two additive, non-breaking improvements:

- **Stable Modal dashboard deep links.** The executor metadata now captures
  the Modal app id (`ap-…`) and worker function id (`fu-…`), and the UI uses
  them to build function-call links in the app-id URL form — which keep
  resolving after an app version is stopped or redeployed (the old links did
  not). Builds without the ids degrade gracefully to the app page, and the
  task-detail view gained a "more details" block listing every captured
  identifier (click-to-copy). **Redeploy your Modal app** to start emitting
  the new ids.
- **`stardag concurrency-limits` CLI.** Manage named concurrency limits from
  the CLI — `list`, `set`, `delete`, `holders`, and `evict` — against the
  active profile/environment, wrapping the registry endpoints. No more
  hand-rolled scripts to create or inspect limits.

---

## v0.10.2 — Modal secret & workspace ergonomics

An SDK-only patch cleaning up Modal registry-credential handling and
fixing UI dashboard deep links. No migration; `pip install -U stardag`
and **redeploy your Modal app**.

- **`StardagApp(stardag_api_key_secret=...)`** — declare the Stardag
  Registry API-key secret once; it is injected into every deployed
  function (all of them talk to the registry). Defaults to the
  `"stardag-api-key"` secret that `stardag modal stardag-api-key create`
  produces, so it works out of the box; pass a `modal.Secret`/name to
  override, or `None` to supply the key another way. A missing by-name
  secret now fails at deploy with a clear, actionable error.

  **Behavior change from 0.10.1:** 0.10.1 propagated _every_
  builder-declared secret to the workers/tick as a stopgap. That is
  reverted — per-function `secrets` are function-local again, and only the
  api-key secret is shared. If you moved the registry secret into
  `builder_settings.secrets` for 0.10.1, you can drop it (the default
  handles it) or pass it explicitly as `stardag_api_key_secret`.

- **Modal workspace now resolves in the UI (app dashboard links).** The
  workspace was missing from executor metadata — it was resolved from the
  Modal token, which isn't available inside Modal containers, and the
  lookup also ignored the personal-workspace case (the slug is the account
  `username`). Both are fixed: the workspace is resolved at deploy time
  (falling back to `username`) and baked into every function, so the
  app-level Modal dashboard link works. (The per-function-call deep-link
  URL format is a separate UI fix landing as a follow-up.)

---

## v0.10.1 — Modal reactive scheduling bug fixes

A bug-fix release for reactive Modal scheduling (shipped in 0.10.0).
**SDK-only — no API change, no migration, no server upgrade.** Run
`pip install -U stardag` and **redeploy your Modal app** so its image
picks up the fixes.

- **Reactive ticks / watchdog no longer crash in fresh containers.** A
  resource provider captured by a serialized Modal function (e.g. the
  scheduler `tick` / `tick_watchdog`) now re-initializes correctly in the
  container instead of returning an uninitialized sentinel.
- **Registry credentials propagate from the builder to the workers and
  tick/watchdog.** Declare the `stardag-api-key` secret once on
  `builder_settings`; workers no longer `401` on their self-reported
  lifecycle events. (Add it per-worker only if you must stay on ≤ 0.10.0.)
- **Re-triggering a reactive build (add-roots / retry) no longer fails on
  a no-overwrite / immutable target root.** The per-build task store is
  write-once; build roots are tracked solely in the registry.

---

## v0.10.0 — Modal as a first-class execution layer

A large feature release that makes Modal a first-class execution layer:
builds and long-running tasks survive restarts, builds can run with no
resident orchestrator at all, concurrency limits move server-side, and
the UI links straight into the Modal dashboard. **Fully backward
compatible — no client-code changes required**: existing builds keep
working unchanged after `pip install -U stardag`. The new
server-dependent features (reactive scheduling and named
concurrency-limit _enforcement_) additionally need a matching
stardag-api version — if you self-host the registry, upgrade the server
first; see [upgrade ordering](#upgrade-ordering--server-before-sdk)
below. (On the hosted registry at stardag.com the server is already
up to date.)

The new execution model is documented in
[Build & Execution](docs/docs/concepts/build-execution.md); the packaged
Modal setup in
[Integrate with Modal](docs/docs/how-to/integrate-modal.md).

### Restart-safe triggering and detached execution

`StardagApp.build_trigger()` triggers a deployed build with the registry
build id minted at the trigger point:

```python
result = stardag_app.build_trigger(tasks)
result.build_id       # registry build id — pass back to re-attach
result.function_call  # spawned Modal FunctionCall handle
```

Any restart of the build function (a Modal retry after preemption, or
re-triggering with the returned `build_id`) **resumes the same build**
instead of creating a new one — already-completed task outputs are
detected during discovery and skipped. Requires registry credentials in
the calling process; `build_spawn` remains for Modal-credentials-only
triggering.

Task execution on Modal is now **detached by default**:
`ModalTaskExecutor` spawns worker invocations as detached Modal function
calls (instead of holding blocking `remote` calls) and records the
function call id with the task's started event. A restarted build
**re-attaches to still-running workers instead of re-executing them** —
a task's execution survives orchestrator crashes. FAIL_FAST and user
cancellation now explicitly cancel the tracked function calls
(previously, workers of a dead build kept running). Opt out with
`ModalTaskExecutor(detached=False)` / `Builder(detached=False)`.

Workers also **self-report their lifecycle** from inside the worker
container — started (with a fresh re-attachable ref), completed plus
artifact upload, suspended (dynamic deps), failed — so registry state
stays accurate even if the build orchestrator dies mid-task. Opt out
with `ModalTaskExecutor(worker_reports_lifecycle=False)` (required when
driving an app deployed with an older stardag version from a newer local
SDK) or `Runner(report_lifecycle=False)`.

### Reactive (tick-based) scheduling — experimental

A build can now run with **no resident orchestrator**:

```python
stardag_app = StardagApp(
    ...,
    watchdog_period_minutes=5,  # optional but recommended
)

result = stardag_app.build_trigger(tasks, reactive=True)
```

Discovery runs at the trigger, and short-lived, idempotent scheduler
**ticks** — spawned by the trigger, by workers finishing tasks, and by
the optional periodic watchdog — drive the build: each tick spawns ready
tasks as detached function calls, probes running refs, self-heals
completions from target existence, and handles terminal states. While
only long-running tasks are in flight, **nothing runs but your tasks** —
no orchestrator container time, and no orchestrator to crash. On a
failure terminal, tasks transitively blocked by the failure are marked
**skipped** (mirroring the resident engine), and failed builds can be
re-triggered with the same `build_id` (failed tasks reset to pending).

Marked experimental: surface and semantics may still change. Requires a
registry and an app deployed with this stardag version; the global
concurrency lock and build-local `ConcurrencyConfig` limits are not
applied by ticks (registry-backed named limits are — see below). See
[Reactive Scheduling](docs/docs/concepts/build-execution.md#reactive-scheduling-no-resident-orchestrator)
and the
[Modal how-to](docs/docs/how-to/integrate-modal.md#reactive-scheduling-no-resident-build-function-experimental).

### Registry-backed named concurrency limits

Environment-level named limits cap how many tasks tagged with a key may
run concurrently — **across builds, processes and machines**, which
build-local `ConcurrencyConfig` semaphores never could. Configure keys
via the API (`PUT /api/v1/concurrency-limits/{key}`) or the new UI admin
page, then attach tasks to keys:

- **Reactive scheduling**: configure a key selector on the deployed app
  — `StardagApp(limit_key_selector=lambda task: ...)`. A denied task
  stays in the frontier and proceeds when a slot frees.
- **Resident builds** (`build` / `build_aio`): pass the new
  `RegistryConcurrencyLimiter` to the existing `ConcurrencyLimiter`
  seam:

```python
from stardag.build import RegistryConcurrencyLimiter

build(
    root,
    concurrency_limiter=RegistryConcurrencyLimiter(
        key_selector=lambda task: ["gpu"] if needs_gpu(task) else [],
    ),
)
```

A task occupies a slot simply by being RUNNING with the key recorded at
start (no leases/TTLs); acquisition is atomic in the task-start
transaction. Both modes share the same slots. Reactive builds self-heal
slots leaked by crashes; resident mode has no automatic healer — the new
holders/evict admin API and UI page are the recovery path for slots held
by a crashed resident build process. See
[Concurrency Limits](docs/docs/concepts/build-execution.md#concurrency-limits).

### Pickle-free task rehydration

New `stardag.task_from_registry_data(task_data, expected_task_id=...)`
reconstructs a task instance from the payload stored at registration —
no pickle involved. Requirements and limits: the defining module must be
imported (task classes register at definition time); nested task fields
must use the polymorphic annotations (`TaskLoads` / `SubClass`, whose
discriminators are embedded recursively); `AliasTask` payloads are
rejected (they embed pickled bytes); the optional identity check guards
against non-round-trippable custom serializers. Reactive scheduler ticks
use it as a fallback when a task's stored pickle is missing or
unloadable, so an app redeploy with compatible task definitions no
longer breaks in-flight reactive builds.

### Executor metadata and UI surfacing

Tasks and builds executed on Modal now record descriptive executor
metadata (app name, workspace, environment, function name). The UI
surfaces it: a "⚡ Modal" badge on tasks, an **Execution** section on the
task detail panel with deep links into the Modal dashboard, a
"Modal: app-name" chip and "reactive" badge on builds, and a new
env-scoped **Concurrency Limits** admin page (manage keys, inspect
holders, evict a stuck holder). Workspace resolution is lazy and
best-effort; override with `StardagApp(modal_workspace=...)` or
`ModalTaskExecutor(modal_workspace=...)`.

### Multiple apps per environment

Reactive builds are **owned by the app that triggered them**: scheduler
ticks from another deployed app in the same environment (typically its
watchdog sweep) forward the wake-up to the owner app's tick instead of
driving the build with the wrong app's code. Move a build to a new app
by re-triggering it from that app.

### Upgrade ordering — server before SDK

All changes are additive — no breaking changes, and older SDKs keep
working against a newer server. If you self-host the registry, **deploy
the upgraded stardag-api (including its DB migrations) before relying on
the new SDK features**:

- **Named concurrency limits**: an older server silently ignores the
  enforcement parameters (no error) — limits are only actually enforced
  once the server is upgraded.
- **Reactive scheduling** requires the new frontier/notify (and
  skip-blocked, retry, roots) endpoints — a matching server version.
- **Executor metadata** and detached re-attach degrade gracefully in
  both directions.

Mixed versions on Modal: driving an app deployed with an older stardag
version from a newer local SDK requires
`ModalTaskExecutor(worker_reports_lifecycle=False)` (the older deployed
workers don't self-report their lifecycle).

---

## v0.9.0 — Build concurrency limits & per-task Modal env overrides

Two additive features, both backward compatible. **No client-code changes
required** — `pip install -U stardag` is sufficient.

### Build-level concurrency limits

`build` / `build_aio` now accept a `ConcurrencyConfig` to bound how many tasks
run at once. It supports an overall cap and named limits applied to tasks via a
callback:

```python
from stardag.build import ConcurrencyConfig

build(
    tasks,
    concurrency_config=ConcurrencyConfig(
        max_concurrent_tasks=32,
        limits={"request-to-service-x": 10},
        key_selector=lambda task: (
            ["request-to-service-x"] if needs_service_x(task) else []
        ),
    ),
)
```

A task may be subject to several named limits at once. Limits are enforced
uniformly across all executors (local, Modal, routed) by gating the executor
submit call, and compose with the global concurrency lock. A task's slot is
released while it is suspended on its own dynamic dependencies and re-acquired
on resume (unlike the global lock, which is held across suspension).
`ConcurrencyLimiter` is a protocol seam for a future global, server-configured
limiter; for now limits are local to a single build.

### Per-task environment overrides for the Modal integration

A `WorkerSelector` can now return a `(worker_name, env_overrides)` tuple in
addition to a bare worker name, where `env_overrides` is a `dict[str, str]`:

```python
def select(task):
    if is_heavy(task):
        return "gpu", {"NUM_WORKERS": "16"}
    return "default"

stardag_app = StardagApp(..., worker_selector=select)
```

The overrides are set in the worker container's environment around the task's
`run` call and restored afterwards — handy for tuning task-specific execution
knobs (worker/thread counts, batch sizes, library env vars) on a per-task
basis without deploying a separate worker. `Runner.__call__` gained an optional
`env_overrides` parameter for this. The `RunFunction` protocol's required
signature is unchanged: existing custom run functions written against the
`(task)`-only signature keep working, with overrides applied to the process
environment around the call. Separately, `ModalTaskExecutor` now caches the
per-worker `modal.Function.from_name` handle instead of recreating it on every
submitted task.

---

## v0.8.1 — Fix `stardag modal deploy` on modal >= 1.4.3

Fixes `stardag modal deploy` crashing at import time when the installed
`modal` SDK is >= 1.4.3:

```
ImportError: cannot import name 'ensure_env' from 'modal.environments'
```

modal 1.4.3 moved `ensure_env` into a private module
(`modal._environments`) without a public re-export. The CLI now inlines
the small environment-resolution logic using modal's public config API
instead, removing the dependency on modal internals. Behaviour is
identical across the full supported modal range (`modal>=1.0.0`).

If you pinned `modal==1.4.2` as a workaround, you can remove the pin
after upgrading.

**No client-code changes** — `pip install -U stardag` is sufficient.

---

## v0.8.0 — `compat_default` compares the raw Python value

Fixes `StardagField(compat_default=...)` so it works for all field types.
The hash-mode drop now compares a field's **raw Python value** against
`compat_default`, instead of the already-serialized value.

`compat_default` exists so adding a field with a backward-compatible default
keeps existing task IDs/hashes unchanged: in hash-mode serialization, a field
whose value equals its `compat_default` is dropped from the hash dump. But the
drop previously compared `compat_default` against the _serialized_ field value.
For any field whose serialized form differs from its Python value — enums
(→ `.value`), tuples (→ lists), or a field with a custom/hash-only serializer —
the comparison failed even at the default, so the field was **not** dropped and
the hash changed anyway. The feature silently no-opped for those types.

It now compares the raw value (`getattr(self, name)`), which works for every
type and is symmetric with the compat-validation path (which already injects
the raw `compat_default`).

### Breaking change

Task IDs/hashes can change for any model that uses `compat_default` on a
non-trivially-serialized field (enum, tuple, custom serializer). Fields with
serialization-invariant types (`int`, `bool`, `str`, plain `float`) are
unaffected. There are two cases:

- **You worked around the bug by passing the serialized form** (e.g.
  `compat_default=["red"]` for a `tuple[Color, ...]` field). That no longer
  matches the raw value, so the field stops being dropped — switch to the
  natural Python form to restore the old hashes (see migration below).
- **You passed the natural form and it silently did nothing.** Adding the field
  had already shifted your task IDs. With the fix the field is now correctly
  dropped, shifting them again — back to the pre-field values you originally
  intended.

If either applies and you need to keep already-materialised outputs reachable,
re-pin via `__version__` or rebuild the affected tasks.

### Migration

Supply `compat_default` in the field's **natural, validated Python form** — the
value the field holds after validation, not its serialized form:

```python
import enum
from typing import Annotated
import stardag as sd

class Color(str, enum.Enum):
    RED = "red"

class Config(sd.Task[None]):
    # before (serialized-form workaround — no longer drops the field):
    colors: Annotated[
        tuple[Color, ...], sd.StardagField(compat_default=["red"])
    ] = (Color.RED,)

    # after (natural Python form — drops the field at its default):
    colors: Annotated[
        tuple[Color, ...], sd.StardagField(compat_default=(Color.RED,))
    ] = (Color.RED,)
```

Note `compat_default` must be **idempotent under validation**: if validation
coerces it (e.g. `[1, 2]` → `(1, 2)` for a `tuple[int, ...]` field), pass the
coerced form (`(1, 2)`), or the serialize-side equality check fails and the
field is not dropped.

---

## v0.7.3 — Correct slug display in `stardag modal` CLI

Fixes a misleading display in `stardag modal deploy` and
`stardag modal stardag-api-key create` where the workspace/environment
slug printed alongside the resolved UUID could come from a different
profile than the one whose IDs were actually used. The CLI now
reverse-looks up the slug from the resolved UUID via the id-cache, or
omits it when no cache entry exists.

This typically affected setups that override `STARDAG_WORKSPACE_ID` /
`STARDAG_ENVIRONMENT_ID` via env vars or a custom `config_provider`
default factory while leaving an unrelated profile active — for example
hypothetical output like
`Environment: <env-a-uuid> (env-b-slug)`, where the UUID resolves to
environment A but the slug is read from a profile pointing at
environment B. The deployed bytes were already correct; only the
printed slug was wrong.

**No client-code changes** — `pip install -U stardag` is sufficient.

---

## v0.7.2 — Build resume status fix and SKIPPED UI polish

Fixes a UX bug where `sd.build(resume_build_id=...)` silently reused the
build id without notifying the registry — so a build that previously
terminated (`failed` / `cancelled` / `completed` / `exit_early`) kept
showing its old terminal status while the SDK actively ran tasks under
it again. The SDK now fires a `BUILD_RESUMED` event immediately after
adopting the resumed id, so the registry flips the build back to
`running` and the UI surfaces a **"running (resumed)"** badge with the
build pinned to the top of the Home list.

**No client-code changes** — `pip install -U stardag` is sufficient.

### What changed in the SDK

- `RegistryABC.build_resume` / `build_resume_aio` (default no-op)
  added. `build`, `build_aio`, `build_sequential`, and
  `build_sequential_aio` invoke it whenever `resume_build_id` is set.
- `APIRegistry.build_resume[_aio]` posts to
  `POST /api/v1/builds/{build_id}/resume`. Older registry servers that
  don't expose this route return FastAPI's default `Not Found` body;
  the SDK swallows that with a warning (same `_is_route_not_found`
  pattern used by `task_skip` and `add_dependencies`) so resumed builds
  still run to completion against an un-upgraded registry — only the
  status-flip in the UI is missing in that combination.

### Compatibility

| SDK / API combination               | Behaviour                                                                                                                                              |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| New SDK + new API (≥ 0.7.2 on both) | Resumed build flips to `running (resumed)` and rises to top of Home list.                                                                              |
| New SDK + old API                   | SDK fires `build_resume[_aio]` → 404 → swallowed with a warning. Build runs to completion; UI shows the old terminal status until the API is upgraded. |
| Old SDK + new API                   | Unchanged behaviour. The new API additions (`/resume`, `last_active_at`, `is_resumed`) are additive.                                                   |

### Drive-by UI polish

The same release also fixes `TaskStatus = "skipped"` rendering across
the UI — previously near-invisible (black-on-dark-blue) on the
build-view task table and missing from the build-view status filter
dropdown. These are UI-only changes and don't affect the SDK; see
[CHANGELOG.md](CHANGELOG.md#072--2026-05-08) for the full list.

---

## v0.7.1 — Multi-root builds and `build_kwargs` on `StardagApp`

Two additive changes to `stardag.integration.modal`, plus one renamed
parameter for consistency with `stardag.build()`.

### What changed

- **Multi-root `build_spawn` / `build_remote`.** Both methods now accept
  either a single `BaseTask` or a `Sequence[BaseTask]`, matching what
  `Builder.__call__` and `stardag.build()` already supported.
- **`build_kwargs` passthrough.** `BuildFunction`, `Builder.__call__` /
  `Builder.build`, `PrefectBuilder.build`, and
  `StardagApp.build_spawn` / `build_remote` all gained a new
  `build_kwargs: dict[str, Any] | None` argument. The default `Builder`
  splats it into `stardag.build(...)`:

  ```python
  stardag_app.build_remote(
      task,
      build_kwargs={"fail_mode": FailMode.CONTINUE},
  )
  ```

  `Builder.build` rejects reserved keys (`tasks`, `task_executor`) with
  `TypeError`.

### Breaking changes

- **`build_spawn` / `build_remote`'s first parameter is renamed
  `task` → `tasks`.** Motivated by consistency with `stardag.build()` and
  the existing `Builder` entry points. Positional callers
  (`build_spawn(my_task)`) are unaffected; only callers using the keyword
  form (`build_spawn(task=my_task)`) need to update.
- **`BuildFunction` protocol gained a 4th parameter, `build_kwargs=None`.**
  Custom build functions passed to `StardagApp(build_function=...)`, and
  `Builder` subclasses overriding `build()`, must accept it (default to
  `None`).

---

## v0.7.0 — FAIL_FAST actually fails fast; explicit SKIPPED status for blocked tasks

Two related fixes to the build loop's failure handling. No breaking
changes — `pip install -U stardag` is sufficient. The behaviour change
matters mainly if you've been running `FailMode.FAIL_FAST` builds with
long-running tasks in flight (Modal worker calls, slow async tasks):
those will now exit promptly on the first failure instead of silently
abandoning the remote calls or blocking on in-flight work to drain.

### What changed

**FAIL_FAST cancels in-flight siblings.** When a task fails, the build
loop processes the rest of the current `asyncio.wait` batch first (so
sibling completions land), then cancels every remaining
`pending_futures` entry. asyncio cancellation propagates into
`modal.Function.remote.aio` and Modal terminates the remote container.
Each cancelled task gets a `TASK_CANCELLED` event and any global lock
it held is released with `completed=False`. Previously the build
re-raised in place — the asyncio cancel never reached the executor,
Modal containers kept running and billing, and the registry left them
stuck in `RUNNING`.

**Tasks blocked by a failed dep emit `TASK_SKIPPED`.** A fixed-point
walk after the build loop emits `task_skip_aio` for any task whose
dependency failed or was cancelled, including transitive descendants.
Applies to both `FAIL_FAST` and `CONTINUE`. Previously they stayed
`PENDING` in the registry forever.

### New API surface (additive)

For users writing custom executors or registries:

- `TaskExecutorABC.cancel(task)` — optional best-effort cancel hook.
  Default no-op. Override for executor-specific termination beyond
  asyncio cooperation. `HybridConcurrentTaskExecutor`'s thread/process
  pools rely on the asyncio.cancel of the wrapping future and the
  inherited no-op (Python can't reliably terminate threads/subprocesses
  anyway, and the existing `teardown(wait=True)` will still block
  until they finish).
- `RegistryABC.task_skip` / `task_skip_aio` — default no-op. The
  `APIRegistry` impl POSTs to a new `/skip` route.
- `TaskCount.cancelled` and `TaskCount.skipped` — new outcome counters
  on `BuildSummary.task_count`, rendered by `__repr__` when non-zero.

### Rollout

The new SDK degrades gracefully against older Registry APIs that lack
the `/skip` route (the SDK swallows the FastAPI default 404 with a
warning — same pattern as `/dependencies`; blocked tasks stay
`PENDING`, matching pre-0.7.0 observable behaviour). Older SDKs are
compatible with the new API since `/skip` is additive. No coordination
required, but the natural sequence is: deploy the API first, then bump
the SDK.

---

## v0.6.1 — Modal-volume disk cache (opt-in) and reload-staleness fix

A small, Modal-focused patch release. Two changes, both isolated to the
`stardag.integration.modal` integration. No breaking changes.

### New: optional local-disk cache for `modalvol://` targets

When you read a `modalvol://<name>/<path>` target _outside_ Modal — i.e.
from your laptop or another machine where the volume isn't mounted —
`get_modal_target` already falls back to an API-based `RemoteFileTarget`
that calls Modal's volume API for every read. For workflows that
re-read the same outputs repeatedly during local development, that's
slow and rate-limit-prone.

You can now wrap that path with a local-disk cache, mirroring the S3
integration's `STARDAG_TARGET_S3_*` knobs:

```bash
export STARDAG_TARGET_MODALVOL_CACHE_ROOT=~/.stardag/cache/modalvol/<workspace>/<env>/
```

Setting this env var is the **sole toggle** — there is no separate
"use cache" flag and no default root. Once set, every API-based read
populates a local cache file under that root; subsequent reads of the
same URI skip the API entirely. On write, the file is uploaded to the
volume first and then published into the cache atomically via a
tmp-file plus `Path.replace`, so a crash during cache population can
never leave a partial entry at the final cache path. Cache refresh
(re-uploading the same URI) works on POSIX and Windows.

When the volume _is_ mounted (running on Modal, or via
`STARDAG_MODAL_VOLUME_MOUNTS` / the auto-mount path),
`get_modal_target` continues to return a
`ModalMountedVolumeFileTarget` that bypasses the RFS entirely — caching
is automatically inactive on Modal workers, no extra configuration
needed.

#### Why no default cache root?

Unlike S3 bucket names, **Modal volume names are only unique within a
`(workspace, environment)` pair**. The same `modalvol://my-vol/foo` URI
can resolve to different content depending on which Modal profile is
active. Because the cache keys entries by URI alone, a default like
`~/.stardag/cache/modalvol/` would silently mix or overwrite cache
files across workspaces and environments — returning stale or
cross-tenant data after a `modal profile activate` switch.

Forcing you to set the root makes the workspace/environment scoping a
deliberate choice. Recommended pattern: include the workspace and
environment in the path, e.g.
`STARDAG_TARGET_MODALVOL_CACHE_ROOT=~/.stardag/cache/modalvol/<workspace>/<env>/`.
For per-volume scoping, use `STARDAG_TARGET_MODALVOL_CACHE_ROOT_BY_PREFIX`
to map specific `modalvol://` prefixes to dedicated cache directories.

#### Full env-var surface

| Env var                                                  | Purpose                                                                                        |
| -------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| `STARDAG_TARGET_MODALVOL_CACHE_ROOT`                     | Sole toggle; absolute path where cache files live. Caching is enabled iff this is set.         |
| `STARDAG_TARGET_MODALVOL_CACHE_ROOT_BY_PREFIX`           | JSON dict mapping `modalvol://...` prefixes to per-prefix cache roots.                         |
| `STARDAG_TARGET_MODALVOL_CACHE_ALLOW_CACHE_CHECK_EXISTS` | Whether `exists()` may answer from the cache without round-tripping to Modal (default `true`). |

### Fix: volume-reload staleness in `ModalMountedVolumeFileTarget`

When a Modal volume _is_ mounted locally,
`ModalMountedVolumeFileTarget` reads files via the local filesystem
(fast, no API calls). To pick up writes committed by other workers, it
calls `volume.reload()` lazily on read-miss. Since v0.5.x, the SDK
imposed a 5-second per-volume cooldown between consecutive reloads to
prevent thundering-herd reloads during a 1000-task discovery scan.

The cooldown had a side-effect that we'd like to apologize for: it
could also suppress a reload that was _needed_. Concretely, if worker
A committed a file at T+4 and worker B called `exists()` on it at
T+4.5, B would skip the reload (cooldown not yet expired since the
last one at T) and incorrectly report the file as missing. Worst-case
observable staleness: up to one full cooldown window (5 seconds).
Producer/consumer polling and tight inter-worker handoff patterns
were the most affected.

This release replaces the cooldown with per-volume **singleflight
coalescing**: the original thundering-herd protection is preserved
(N concurrent `exists_aio()` callers still produce only one reload),
but a caller that arrives _after_ the in-flight reload was issued is
no longer suppressed — it correctly triggers a fresh reload of its own
to cover writes that may have landed in between.

#### What this means in practice

- Async discovery scans (the canonical thundering-herd case): unchanged
  — still ~1 reload per concurrent burst.
- Producer/consumer signalling: writes are now visible on the very next
  poll instead of after up to a 5-second wait.
- Sequential bursts of `exists()` calls on missing files (rare in
  practice — `ModalMountedVolumeFileTarget` is used inside Modal where
  the build engine is async) will reload per call instead of every 5s.
  If this turns out to bite, a small cooldown can be reintroduced on
  top of the new "always re-check" caller contract without
  reintroducing the original bug.

#### Also: cross-loop safety for the async reload lock

`asyncio.Lock` instances are bound to the running event loop at
acquire-time. The lock cache is now keyed by
`(volume_name, id(running_loop))`, so a fresh `asyncio.run()` gets its
own lock instance instead of reusing one bound to a now-closed loop —
fixes a latent `RuntimeError`/deadlock for code that calls
`asyncio.run()` repeatedly.

### Migration

None — both changes are backwards-compatible. `pip install -U stardag`
is sufficient. To opt in to caching, set
`STARDAG_TARGET_MODALVOL_CACHE_ROOT` to a workspace/environment-scoped
path of your choice.

---

## v0.6.0 — Discover-time task registration & bulk register

The build engine now registers every task with the registry as it's
discovered (in post-order DFS), in a single bulk HTTP call per discover
walk. The full DAG appears in the UI immediately rather than appearing
leaves-first as tasks become runnable, and the table view stays in a
stable order across refreshes.

### What changed in your build runs

Before v0.6.0:

```
[Discovery walks the DAG locally]
[Build runs]
   leaf-1 starts → registry sees leaf-1 for the first time
   leaf-2 starts → registry sees leaf-2 for the first time
   ...
   parent starts → registry sees parent
[UI shows tasks appearing in execution order, often leaves-first]
```

In v0.6.0:

```
[Discovery walks the DAG locally — collecting tasks in post-order]
[Bulk-register: chunks of 50 tasks per POST, gzipped on the wire]
[UI immediately shows the full DAG, in stable post-order]
[Build runs — each task already exists in the registry]
```

For large fan-out DAGs — think a parent whose

```python
def requires(self):
    return [Process(chunk=c) for c in self.chunks]
```

declares 500 deps — this is the difference between 500 sequential
HTTP round-trips at task-start time (the v0.5.x behaviour) and 10
bulk POSTs during discover (the v0.6.0 behaviour, registering all 500
deps + the parent up front). The chunk size of 50 is deliberately well
under the API's 1000 hard cap — keeps DB transactions short, keeps
request bodies friendly even with fat task specs, and limits the blast
radius of a chunk-level failure in `warn` mode.

> **Note**: dynamic deps yielded _one at a time_ from `run()` /
> `run_aio()` (`for chunk in chunks: yield Process(chunk)`) are still
> sequential — each yield blocks until the yielded dep completes
> before the generator advances. Bulk register only batches what's
> already in `requires()` (or what's yielded as a single list /
> tuple in one go: `yield [Process(c) for c in chunks]`). The DAG
> shape determines the batch shape; v0.6.0 just stops paying N
> round-trips to register the deps it can already see.

Request bodies above 1KB are gzipped before sending — bulk payloads
with repeated JSON structure compress 5–10× typically — and the server
transparently decompresses via a new `GZipRequestMiddleware`. Old SDKs
keep sending plain JSON; the middleware passes them through unchanged.

### Compatibility — the short version

- **Old SDK ↔ new server**: works unchanged. The per-task
  `POST /builds/{id}/tasks` endpoint hasn't changed semantics, and the
  new `is_phantom` field on responses is silently ignored by old
  Pydantic models.
- **New SDK ↔ old server**: works. The SDK calls the new bulk endpoint
  first; on a 404 ("missing route") it falls back to per-task
  registration with a warning. You lose the per-discover single-call
  perf win until the API is upgraded, but builds keep working.
- **You can deploy in either order.** Server-first is recommended so
  early SDK upgraders immediately get the bulk-call optimisation.

### Migration: direct callers of `APIRegistry.task_start[_aio]`

> **Skip this section** if you only build via `build()`, `build_aio()`,
> `build_sequential()`, or `build_sequential_aio()`. The build engines
> are updated and shield you from the contract change.

`APIRegistry.task_start[_aio]` no longer auto-calls `task_register[_aio]`
before emitting the start event. The `/start` endpoint is now pure — it
returns 404 if the task hasn't been registered.

```python
# v0.5.9 and earlier — task_start_aio auto-registered.
await registry.task_start_aio(build_id, task)

# v0.6.0 — you must register first.
await registry.task_register_aio(build_id, task)
await registry.task_start_aio(build_id, task)
```

If you subclass `RegistryABC` directly: no migration needed — your
subclass continues to work as before. The default
`RegistryABC.task_register_bulk[_aio]` falls back to looping
`task_register[_aio]` per task, so you don't need to override it
unless your backend has an efficient batch path.

### Behaviour notes (most users won't notice)

- **Sequential build registers in post-order DFS** (leaves before
  parents) where it previously used pre-order. Visible only in the
  registry / UI ordering, not in any API.
- **`build_fail(_aio)` now emitted when discovery raises.** If a
  task's `requires()` or `complete()` throws during discovery (rare),
  the build is now properly marked failed in the registry instead of
  being left in RUNNING state forever.
- **Phantom rows are filtered out of the build task table in the UI.**
  These auto-created placeholder rows used to flash up briefly between
  parent and child registration; they no longer occur in normal
  operation (post-order ensures deps register first), but if one
  legitimately exists — e.g. a build crashed mid-discover and left
  orphan rows — the UI hides it from the table. The DAG view still
  renders it.

### Also in this release

- **New `RegistryABC.task_register_bulk[_aio]` method** with a default
  loop-`task_register` implementation. `APIRegistry` overrides it to
  POST `/tasks/bulk`. Custom registries get the loop default for free
  but can override for batched backends.
- **`is_phantom` exposed on `TaskResponse`** so other API consumers
  can distinguish placeholder rows from real registered tasks.
- **Discover-walk race fix in concurrent build**: when two siblings
  shared a dep (diamond DAG), the fast-path
  `if task.id in task_states: return` could let one sibling's parent
  append to the registration order ahead of the still-in-flight dep,
  re-introducing the phantom window. The fast-path now awaits a
  per-task `discover_done` event, ensuring deps always register
  before parents even under sibling concurrency.

---

## v0.5.9 — Dynamic deps visible in the DAG view

Dynamically-yielded dependencies now register as graph edges in the Registry,
so the DAG view can finally render the parent → yielded-dep relationship.
Before v0.5.9, a task yielded from a `run()` / `run_aio()` generator only
had its own static `requires()` chain recorded — the yielded dep appeared as
a disconnected node in the DAG view.

```python
import stardag as sdag

class Orchestrator(sdag.Task[int]):
    source_uri: str

    def requires(self):
        return GetChunksToProcess(source_uri=self.source_uri)

    def run(self):
        specs = self.requires().load()
        chunks = [TransformChunk(chunk=LoadChunk(spec=s)) for s in specs]
        yield chunks  # ← these edges now reach the registry
        self._save(sum(c.load() for c in chunks))
```

In the UI:

- **Static edges** (declared via `task.requires()`) render as solid grey
  lines — unchanged.
- **Dynamic edges** (yielded from `run()` / `run_aio()`) render as
  _dashed_ grey lines. Hover an edge to see a tooltip explaining it was
  yielded at runtime.

### Registry protocol addition

A new method `RegistryABC.task_add_dependencies(_aio)` has been added. It
accepts a task plus a list of upstream tasks and an `is_dynamic` flag.
Default implementations on in-memory registries (`NoOpRegistry` etc.) are
no-ops. `APIRegistry` POSTs to the new
`POST /builds/{build_id}/tasks/{task_id}/dependencies` endpoint. Users who
subclass `RegistryABC` get the no-op default for free.

### Backward compatibility with older Registry API

If your SDK is newer than the deployed Registry API (no
`/dependencies` endpoint yet), the SDK call swallows the specific
FastAPI "missing route" 404 (`{"detail": "Not Found"}`) and logs a
warning — your builds keep working, you just won't see dynamic edges in
the DAG view until the API is upgraded. App-level 404s (`"Build not
found"`, `"Task … not registered …"`) still propagate normally.

### Requires a Registry API update

The companion API change (`is_dynamic` column on `task_dependencies` +
the new `/dependencies` endpoint) ships as part of the same release of
the platform. To see dynamic edges in the UI, deploy the updated Registry
API **before** upgrading the SDK (the SDK tolerates the old API with a
warning; reverse ordering loses the new-edge persistence until the SDK is
bumped).

### Also in this release

- **`max_per_type_per_level` grouping now applies at depth=0**. The
  `GET /builds/{id}/graph` endpoint previously only grouped when
  `upstream_depth` or `downstream_depth` was > 0 — the default in-build
  view ignored the setting. Builds with many structurally-identical tasks
  (e.g. a 50-chunk parallel fan-out) now collapse those into batch nodes
  in the default view.
- **Group edges inherit `is_dynamic`**: when same-type tasks collapse
  into a batch node, the resulting aggregate edge is marked dynamic if
  _any_ underlying contributor is dynamic.
- **New example**:
  `stardag_examples.general.dynamic_deps_demo` — a small pipeline with
  one static dep feeding dynamic yields (`Orchestrator` reads a
  `GetChunksToProcess` result to decide what to yield), each yielded
  task having its own static require. Exercises both edge types in a
  single DAG.

---

## v0.5.8 — Dynamic deps fixes: sequential build & async generators & Modal

This release is primarily a correctness fix for dynamically-yielded tasks plus expanded support for the pattern across all executors.

### Fix: `build_sequential` resolves the `requires()` chain of yielded tasks

`build_sequential` (and `build_sequential_aio`) previously executed a
dynamically yielded task directly, skipping any static `requires()` that task
declared. The concurrent `build()` already resolved them first.

```python
import stardag as sdag

class Leaf(sdag.Task[int]):
    value: int
    def run(self):
        self._save(self.value * 10)

class Middle(sdag.Task[int]):
    dep: sdag.TaskLoads[int]
    def requires(self):
        return self.dep
    def run(self):
        self._save(self.dep.load() + 1)

class Orchestrator(sdag.BaseTask):
    def complete(self):
        return False
    def run(self):
        middle = Middle(dep=Leaf(value=5))
        yield middle
        # At this point Middle — and Leaf, its static require — must be complete.
```

Before v0.5.8: `sdag.build_sequential(Orchestrator())` would run `Middle.run()`
before `Leaf.run()`, and `Middle` would fail with `FileNotFoundError` on
`self.dep.load()`.

After v0.5.8: both sequential and concurrent executors build `Leaf` first,
then `Middle`, then resume `Orchestrator`. ([#118](https://github.com/stardag-dev/stardag/issues/118))

No code changes needed — existing tasks that relied on the concurrent
`build()` will now work with `build_sequential()` as well.

### New: async generator dynamic dependencies

You can now declare dynamic dependencies from an `async def run_aio` as an
**async generator**:

```python
import stardag as sdag

class AsyncOrchestrator(sdag.Task[int]):
    limit: int

    async def run_aio(self):  # type: ignore[override]
        range_task = make_range(limit=self.limit)
        yield range_task
        # Build system ensures range_task is complete here
        values = await range_task.load_aio()
        await self._save_aio(sum(values))
```

Both the sequential and concurrent build executors detect async generators
via `inspect.isasyncgenfunction` and drive them with `async for`. The yield
semantics are identical to sync generators: after `yield task`, the build
system has ensured `task` is complete before execution resumes.

### New: Modal integration handles dynamic deps

Generators cannot be pickled, so `ModalTaskExecutor` couldn't previously
handle tasks that yielded dynamic deps. `Runner.run()` now drives generators
(sync and async) in the worker container and returns a `TaskStruct` of
yielded deps. The build system builds those deps and re-invokes the task —
on re-execution the generator advances past the previously-yielded batch.
This mirrors the existing behavior of `_run_task_in_process` for the
subprocess executor.

Async-only tasks (`run_aio` without `run`) are now also supported in Modal:
they're executed via `asyncio.run(task.run_aio())` in the worker.

### Minor breaking change: `@task` rejects generator functions

Generator and async-generator functions are no longer accepted by the
`@task` decorator:

```python
import stardag as sdag

@sdag.task
def bad(a: int) -> int:
    yield a   # raises TypeError at decoration time
```

Dynamic dependencies were never properly supported by the decorator API —
the class-based Task API is where the full machinery lives (type
annotations for yielded tasks, `requires()`, etc.). The change surfaces the
mismatch loudly instead of silently producing a task that misbehaves.
Migrate to a `Task` subclass:

```python
import stardag as sdag

class Good(sdag.Task[int]):
    a: int
    def run(self):
        yield some_dep(self.a)
        self._save(...)
```

### Also in this release

- **Sequential build consistency.** `_run_task_sequential[_aio]` now routes
  all dep discovery through a `runtime_discover()` wrapper that registers
  previously-complete tasks surfaced at runtime (e.g. a static dep of a
  dynamically-yielded task that's already on disk). Those tasks now appear
  in the build's task list in the Registry as `task_register` +
  `task_complete` events, instead of being silently excluded.
- **Modal integration tests.** New `lib/stardag/tests/test_integration/test_modal/test_runner.py`
  unit tests for `Runner.run()` dispatch behavior (no Modal account needed),
  and `TestEndToEndDynamicDepsBuild` in
  `lib/stardag/tests/test_integration/test_modal/test__app.py` covers the
  full remote round-trip for async-only tasks and sync/async dynamic deps.

### Known limitations

- **Runtime config override for Modal.** `StardagApp.build_remote` does not
  yet forward runtime configuration (e.g. target root overrides) to remote
  build/worker containers. Test isolation on Modal therefore relies on
  distinct task parameters plus pre/post volume wipes, rather than the
  cleaner `test_harness`-style per-test subpath override used locally.
  Tracked as [#121](https://github.com/stardag-dev/stardag/issues/121).

---

## v0.5.7 — Support for user-defined generic task classes

User-defined generic tasks can now be declared and instantiated directly —
two long-standing blockers have been removed without introducing any new
wire format or hash dependency.

### Unblocker 1: generic tasks get a `__type_id__`

Previously, any class with unresolved `__parameters__` was silently skipped
during polymorphic registration — so no `__type_id__` was attached. That
meant a user-defined generic task like

```python
from typing import Generic, TypeVar
import stardag as sd

ItemT = TypeVar("ItemT")

class MyGenericTask(sd.Task[list[ItemT]], Generic[ItemT]):
    deps: list[sd.TaskLoads[ItemT]]
    def run(self):
        self._save([d.load() for d in self.deps])

MyGenericTask(deps=[...])  # AttributeError: __type_id__ (at model_dump)
```

failed at the first `model_dump()`. The registration filter now only skips
**parameterized generic aliases** (`Task[int]`, not real classes) and
classes explicitly marked `__stardag_abstract__ = True`. `Task`,
`LoadableTask`, and `TargetTask` carry the marker, so their current
unregistered status is preserved. Any user-defined generic task is
registered under its own name and works end-to-end.

### Unblocker 2: `SubClass[T]` inside generic tasks

A generic task that wants to dispatch polymorphically on its TypeVar can
now declare:

```python
from typing import Generic, TypeVar
import stardag as sd
from stardag.polymorphic import PolymorphicRoot, SubClass

class ParamsBase(PolymorphicRoot): ...
ParamT = TypeVar("ParamT", bound=ParamsBase)

class MyGenericTask(sd.Task[int], Generic[ParamT]):
    params: SubClass[ParamT]
    # ...
```

Previously, the `SubClass[T]` annotation raised `TypeError: Polymorphic()
can only be used with PolymorphicRoot subclasses` at class-body time
because the TypeVar itself isn't a `PolymorphicRoot`. The schema builder
now treats a TypeVar as its `__bound__` for the generic form; Pydantic
re-invokes it with the concrete type for each parameterized form
(`MyGenericTask[Concrete]`), which narrows validation strictly. Unbounded
TypeVars still raise a clear `TypeError` at schema-build time.

### What remains class-definition-time

A TypeVar on a generic `Task` is a **static-typing convenience**. Runtime
behavior — serializer selection, target path, validators — is baked in at
class-definition time. If you need _different_ runtime behavior for
different type parameters (e.g. a distinct serializer for `MyTask[int]`
vs `MyTask[str]`), define a concrete subclass:

```python
class MyInt(MyGeneric[int]): pass
```

Concrete subclasses get their own `__type_id__` and hash distinctly;
parameterized aliases (`MyGeneric[int]`) do not — they share the generic
class's `__type_id__` and hash identically to the bare form. This is an
intentional invariant: **different `__type_id__` ⇔ different class with
different runtime behavior**.

### What this release does NOT do

An earlier iteration of this branch also pickle-transferred resolved type
args in the serialized payload (under `__type_args`), so distinct
parameterizations like `MyGeneric[int](...)` and `MyGeneric[str](...)`
hashed distinctly and round-tripped back to the parameterized class. We
decided against that path:

- It coupled task id stability to pickle output, which is version-
  sensitive (task ids could drift across Python minor versions).
- The `Task` machinery already draws the runtime-behavior line at
  concrete subclasses (parameterized aliases don't get their own
  serializer anyway). Introducing a finer hash granularity than the
  behavior granularity would be a surprise, not an asset.
- Users who genuinely need per-parameterization ids have a clear,
  already-supported path: concrete subclass.

If this tradeoff doesn't hold for a future use case, the pickle-transfer
design is recoverable from the PR history.

---

## v0.5.6 — Softer default for generic-type-mismatch handling

`Polymorphic(on_generic_type_mismatch=...)` — the option that controls what
happens when the best-effort generic-args compatibility check inside
`SubClass[...]` annotations fires — now defaults to `"warn"` instead of
`"raise"`. The same default applies transitively to plain `SubClass[T]`
annotations and to `TaskLoads[T]`-driven dispatch, which all flow through
`Polymorphic()`.

### Why

The compatibility check is heuristic and occasionally produces false positives
on patterns that are safe in context (different origins without a mapper,
nested `Annotated[...]`, etc.). A hard `ValidationError` on every such case
was too strict for what is ultimately an informational signal. A warning
surfaces the same information without blocking otherwise-valid code.

### Env var override: `STARDAG_POLYMORPHIC_ON_GENERIC_TYPE_MISMATCH`

The mode can now be controlled globally via
`STARDAG_POLYMORPHIC_ON_GENERIC_TYPE_MISMATCH`. Accepted values are `"raise"`,
`"warn"`, or `"ignore"`. Any other value raises a clear `ValueError`.
Resolution order:

1. Explicit non-`None` arg on `Polymorphic(...)` — always wins.
2. Env var.
3. Fallback to `"warn"`.

Resolution happens at validation time, so toggling the env var takes effect
live (useful with `monkeypatch.setenv(...)` in tests).

### Migration

- **Tolerate the warnings** (do nothing) — new default.
- **Silence them entirely** — `export STARDAG_POLYMORPHIC_ON_GENERIC_TYPE_MISMATCH=ignore`.
- **Restore the old strict behavior** — `export STARDAG_POLYMORPHIC_ON_GENERIC_TYPE_MISMATCH=raise`.
- **Per-field override** — pass `Polymorphic(on_generic_type_mismatch="raise")` (or `"warn"` / `"ignore"`) explicitly; that wins over the env var.

The emitted warning now carries a suppression hint so users encountering it
know how to silence it:

```
UserWarning: Value of type LoadsIntTask is not compatible with expected type
... (suppress by setting STARDAG_POLYMORPHIC_ON_GENERIC_TYPE_MISMATCH=ignore)
```

---

## v0.5.5 — Customizable Modal Builder and Runner

The Modal integration now uses subclassable `Builder` and `Runner` classes
instead of fixed functions. Override `setup()`/`teardown()` to add custom
container-level initialization without replacing the entire build/run logic.

### Breaking changes

- `builder_type` parameter removed from `StardagApp.__init__` — use
  `build_function=MyBuilder()` instead.
- `default_build`/`default_run` functions removed — use `Builder`/`Runner` classes.
- `BuildFunction` protocol signature changed to
  `(tasks, worker_selector, app_name) -> BuildSummary`.
- `build_remote`/`build_spawn` kwargs: `task=` → `tasks=`, `modal_app_name=` → `app_name=`.

### Usage

```python
from stardag.integration.modal import StardagApp, Builder, Runner, FunctionSettings

class MyBuilder(Builder):
    def setup(self, tasks):
        super().setup(tasks)
        configure_my_environment()

class MyRunner(Runner):
    def setup(self, task):
        super().setup(task)
        torch.cuda.set_device(0)

app = StardagApp(
    "my-app",
    build_function=MyBuilder(),
    run_function=MyRunner(),
    builder_settings=FunctionSettings(image=image),
    worker_settings={"default": FunctionSettings(image=image)},
)
```

Subclasses work without calling `super().__init__()` — the `finalize()`
wrapper functions handle Modal compatibility automatically.

### New: `stardag.testing.modal`

Test tasks (`make_range`, `sum_list`) and `create_test_app()` factory for
Modal integration tests, defined inside the package for container serialization.

---

## v0.5.4 — Fix modal >= 1.4 compatibility

`import stardag.integration.modal` broke on `modal >= 1.4` due to the removed
`modal.gpu` module. The `GPU_T` type is replaced with `str | list[str]`, which
is what the modal 1.x API actually accepts.

---

## v0.5.3 — Secret masking for auth credentials

`RegistryAuth.api_key` and `RegistryAuth.access_token` now use Pydantic
`SecretStr` instead of plain `str`. This means secrets are automatically masked
as `**********` in `repr()`, `str()`, `model_dump()`, and log output.

**Migration**: If you read these fields directly, call `.get_secret_value()`
to get the plain string:

```python
config = get_config()
if config.registry and config.registry.auth.api_key:
    key = config.registry.auth.api_key.get_secret_value()
```

Truthiness checks still work (`if config.registry.auth.api_key:` is fine).

### Env var rename: `STARDAG_API_URL`

`STARDAG_REGISTRY_URL` is renamed to `STARDAG_API_URL` for consistency with
`STARDAG_API_KEY` and `STARDAG_API_TIMEOUT`. The old name still works as a
deprecated alias (with a `DeprecationWarning`).

### Bug fix: token auth with env var overrides

When `STARDAG_API_URL`/`STARDAG_WORKSPACE_ID`/`STARDAG_ENVIRONMENT_ID` are
set directly (bypassing profile for connection details), the loader now still
inherits user and registry_name from the active profile. This fixes OIDC token
auth failing in setups that override the URL but rely on a profile for identity.

---

## v0.5.2 — Configuration cleanup and auth token auto-refresh

This release restructures the configuration system and adds automatic JWT token
refresh during builds. **Breaking changes are limited to the configuration/auth
layer** — the core SDK for defining tasks, building DAGs, and working with
targets is completely unaffected.

### Breaking changes

If you access `StardagConfig` fields programmatically, the following paths changed:

| Before                          | After                                                       |
| ------------------------------- | ----------------------------------------------------------- |
| `config.api.url`                | `config.registry.url` (check `config.registry is not None`) |
| `config.api.timeout`            | `config.registry.timeout`                                   |
| `config.context.workspace_id`   | `config.registry.workspace_id`                              |
| `config.context.environment_id` | `config.registry.environment_id`                            |
| `config.context.user`           | `config.registry.auth.user_email`                           |
| `config.access_token`           | `config.registry.auth.access_token`                         |
| `config.api_key`                | `config.registry.auth.api_key`                              |
| `config.context.profile`        | `config.context.profile` (unchanged)                        |
| `config.context.registry_name`  | `config.context.registry_name` (unchanged)                  |

`config.registry` is `None` when no registry is configured (offline/local mode).

Removed symbols: `APIConfig`, `ContextConfig`, `DEFAULT_API_URL`.

`RegistryConfig` repurposed: was `RegistryConfig(url: str)` (TOML entry), now
`RegistryConfig(url, workspace_id, environment_id, auth, timeout)` (runtime config).
TOML registry entries are plain `dict[str, str]` in `TomlConfig`.

The `config/__init__.py` public API is now explicit. Internal symbols must be
imported from submodules: `from stardag.config.cache import _looks_like_uuid`.

### New: auto-refresh JWT tokens

`APIRegistry` now transparently refreshes expired JWT tokens before each API
request. This fixes a bug where long-running builds with browser-login auth
would fail when the short-lived token expired mid-execution.

### New: STARDAG_NO_REGISTRY

Set `STARDAG_NO_REGISTRY=1` to force offline/local mode. The registry provider
returns `NoOpRegistry` and `config.registry` is `None`.

---

## v0.5.1 — Automatic version field default

Small quality-of-life improvement: the `version` instance field on task classes now
automatically defaults to `cls.__version__`, eliminating the boilerplate
`version: str = __version__` that previously had to be repeated in every versioned
task subclass.

**Before:**

```python
class MyTask(sd.Task[int]):
    __version__ = "1"
    version: str = __version__  # ← required boilerplate
```

**After:**

```python
class MyTask(sd.Task[int]):
    __version__ = "1"  # version field defaults automatically
```

Existing code that already declares `version: str = __version__` continues to work
without any changes. Stored/serialized tasks are also unaffected — explicit `version`
values are always preserved.

---

## v0.5.0 — LoadValidator, Test Harness, and Build System Robustness

This release introduces load-time validation, a testing utility, and significant build system improvements. **No breaking changes** — all additions are backward-compatible.

### New: `LoadValidator[T]`

Validators that run automatically when data passes through `Task._save()` and `Task.load()`. Attach them via `typing.Annotated`, following the same pattern as serializers. Validators can reject (raise) or transform (return modified value), and multiple validators chain left-to-right.

```python
import typing
import stardag as sd

class NonEmpty(sd.LoadValidator[list]):
    def validate(self, value: list) -> list:
        if not value:
            raise ValueError("List must not be empty")
        return value

class MyTask(sd.Task[typing.Annotated[list[int], NonEmpty()]]):
    def run(self):
        self._save([1, 2, 3])  # validated before saving

# Also works with @task decorator
@sd.task
def my_task() -> typing.Annotated[list[int], NonEmpty()]:
    return [1, 2, 3]
```

**Attribute-based escape hatch**: For cases where subclassing `LoadValidator` causes MRO conflicts, any class with `stardag_load_validator = True` and a `validate()` method is also discovered.

### New: `test_harness`

A context manager in `stardag.testing` that sets up an isolated test environment with temporary target root directories and a `NoOpRegistry`:

```python
from stardag.testing import test_harness

def test_my_pipeline():
    with test_harness():
        task = MyTask(param="value")
        task.complete()
        result = task.load()
        assert result == expected
```

### New: `get_default_relpath()`

Standalone public utility for constructing default task output relpaths. Previously this logic was internal to `Task._relpath`:

```python
import stardag as sd

relpath = sd.get_default_relpath(task, extension=".json")
```

### New: `BuildSummary.raise_on_failure()`

Raises a new `BuildFailed` exception (with `.summary` attribute) when the build status is `FAILURE`:

```python
from stardag import build

summary = build([my_task])
summary.raise_on_failure()  # raises BuildFailed if any task failed
```

### Build System Improvements

- **`on_registry_failure` parameter** on all build functions (`build`, `build_aio`, `build_sequential`, `build_sequential_aio`) — `"warn"` (default) or `"raise"` to control registry error handling.
- **`register_all` flag** — opt-in full DAG registration, ensuring all tasks (including already-complete dependencies) are registered in the registry for complete graph visibility.
- **FAIL_FAST fix**: Task exceptions now properly propagate to the caller in both sequential and concurrent builds.
- **Deadlock detection** in sequential builds.
- **`TaskExecutionError`**: Wraps executor exceptions with pre-formatted tracebacks for better debugging across thread/process boundaries.
- **Commit hash traceability**: All task/build lifecycle events include the git commit hash in metadata.

### Other Improvements

- All serializers are now hashable (Pydantic generic cache compatibility with `Annotated` types).
- `TaskLoads[Annotated[T, ...]]` validation fixed — `Annotated` wrappers are now stripped in type compatibility checks.
- `Task.from_registry(id)` accepts `str | UUID`.
- `artifacts()` / `artifacts_aio()` return `Sequence` instead of `list`.
- `ResourceProvider.is_initialized()` added.

---

## v0.4.0 — Breaking: Target & Serializer Type Hierarchy Restructure

The target and serializer type hierarchies have been restructured to cleanly support both file and directory targets through a unified `Task` interface.

### Rationale

The previous hierarchy had `FileSystemTarget` serving double duty — it was both the minimal base protocol and the full file-oriented target. This made it impossible to properly type directory targets within the same hierarchy. The restructure introduces a clear separation: `FileSystemTarget` (minimal base with `uri` + `exists()`) → `FileTarget` (file I/O) / `DirectoryTarget` (directory of sub-targets).

### What Changed

#### Target Renames

| Before                         | After                          | Description                                                                                           |
| ------------------------------ | ------------------------------ | ----------------------------------------------------------------------------------------------------- |
| `FileSystemTarget` (old, full) | `FileTarget`                   | File-oriented target with `open()`, `proxy_path()`, etc.                                              |
| _(new)_                        | `FileSystemTarget`             | Minimal base protocol: `uri` + `exists()`. Both `FileTarget` and `DirectoryTarget` inherit from this. |
| `RemoteFileSystemTarget`       | `RemoteFileTarget`             | Remote file target (S3, Modal volumes, etc.)                                                          |
| `InMemoryFileSystemTarget`     | `InMemoryFileTarget`           | In-memory file target for testing                                                                     |
| `LocalTarget`                  | `LocalFileTarget`              | Local filesystem file target                                                                          |
| `ModalMountedVolumeTarget`     | `ModalMountedVolumeFileTarget` | Modal mounted volume file target                                                                      |
| `_FileSystemTargetGeneric`     | `_FileTargetGeneric`           | Internal generic base for file targets                                                                |
| `_FSTargetType`                | `_FileTargetType`              | Internal TypeVar for file target types                                                                |

#### Serializer Changes

| Before                | After                          | Description                                       |
| --------------------- | ------------------------------ | ------------------------------------------------- |
| `Serializer[LoadedT]` | `Serializer[LoadedT, TargetT]` | Now parameterized by target type                  |
| _(new)_               | `FileSerializer[LoadedT]`      | Alias for `Serializer[LoadedT, FileTarget]`       |
| _(new)_               | `DirectorySerializer[LoadedT]` | Alias for `Serializer[LoadedT, DirectoryTarget]`  |
| `Serializable`        | `FileSerializable`             | File target + serializer wrapper                  |
| _(new)_               | `DirectorySerializable`        | Directory target + serializer wrapper             |
| `SelfSerializing`     | `SelfFileSerializing`          | Protocol for file self-serializers                |
| `SelfSerializer`      | `SelfFileSerializer`           | Serializer for `SelfFileSerializing` objects      |
| _(new)_               | `SelfDirectorySerializing`     | Protocol for directory self-serializers           |
| _(new)_               | `SelfDirectorySerializer`      | Serializer for `SelfDirectorySerializing` objects |

#### Factory & Helper Renames

| Before                        | After                             | Description                             |
| ----------------------------- | --------------------------------- | --------------------------------------- |
| `get_target()` (module-level) | `get_file_target()`               | Get a file target for a relative path   |
| `TargetFactory.get_target()`  | `TargetFactory.get_file_target()` | Method on factory class                 |
| `TargetPrototype`             | `FileTargetPrototype`             | Type alias for file target constructors |

### New: Directory Serializer Support in `Task`

`Task[T]` now automatically detects directory serializers and creates the appropriate target type:

```python
from typing import Annotated
import stardag as sd
from stardag.target import DirectoryTarget

class MyDirectorySerializer:
    target_type = DirectoryTarget

    def dump(self, obj, target: DirectoryTarget) -> None:
        with (target / "data.json").open("w") as f:
            f.write(json.dumps(obj))
        target.mark_done()

    def load(self, target: DirectoryTarget):
        with (target / "data.json").open("r") as f:
            return json.loads(f.read())

# Task automatically creates a DirectoryTarget
class MyTask(sd.Task[Annotated[dict, MyDirectorySerializer()]]):
    def run(self):
        self._save({"key": "value"})
```

### Migration Guide

1. **`FileSystemTarget` → `FileTarget`** in type annotations for file-oriented targets:

   ```python
   # Before
   class MyTask(sd.TargetTask[sd.FileSystemTarget]):
       def target(self) -> sd.FileSystemTarget:
           return sd.get_target("path.txt")

   # After
   class MyTask(sd.TargetTask[sd.FileTarget]):
       def target(self) -> sd.FileTarget:
           return sd.get_file_target("path.txt")
   ```

2. **`get_target()` → `get_file_target()`**:

   ```python
   # Before
   sd.get_target("path/file.json")

   # After
   sd.get_file_target("path/file.json")
   ```

3. **`Serializable` → `FileSerializable`**:

   ```python
   # Before
   from stardag.target.serialize import Serializable
   Serializable(wrapped=target, serializer=s)

   # After
   from stardag.target.serialize import FileSerializable
   FileSerializable(wrapped=target, serializer=s)
   ```

4. **`SelfSerializing` → `SelfFileSerializing`**, **`SelfSerializer` → `SelfFileSerializer`**

5. **`RemoteFileSystemTarget` → `RemoteFileTarget`**, **`InMemoryFileSystemTarget` → `InMemoryFileTarget`**

6. **`LocalTarget` → `LocalFileTarget`**, **`ModalMountedVolumeTarget` → `ModalMountedVolumeFileTarget`**

### Quick Find-and-Replace

```
sd.FileSystemTarget  →  sd.FileTarget         (for file-oriented targets)
sd.get_target(       →  sd.get_file_target(
Serializable(        →  FileSerializable(
SelfSerializing      →  SelfFileSerializing
SelfSerializer       →  SelfFileSerializer
RemoteFileSystemTarget  →  RemoteFileTarget
InMemoryFileSystemTarget  →  InMemoryFileTarget
LocalTarget          →  LocalFileTarget
ModalMountedVolumeTarget  →  ModalMountedVolumeFileTarget
```

---

## v0.3.0 — Breaking: Task Class Hierarchy Rename + LoadableTask + TaskLoads Update

The task class hierarchy has been renamed for clarity and a new `LoadableTask` abstraction has been introduced for better composability.

### Rationale

- **`LoadableTask` / adding `load()` to the task itself**: For downstream tasks, we only care about _what type is loaded_, not what type the `Target` has beyond that. In some cases, it is convenient not to implement a Target at all.
- **`output()` renamed to `target()`**: `output()` was taken from Luigi, where it was paired with `input()` (which mapped each dependency's `output()` into a corresponding struct). In Luigi, the Target was the only first-class representation of a task's result, so the naming made sense. In Stardag, the _loaded type_ is the primary result of a task — it's what powers type-hinted composability and why we don't have a Luigi-style `input()`. Given that, `output()` is confusingly close to the concept of "the task's result", while `target()` maps 1:1 to the data type it returns.
- **`AutoTask` renamed to `Task`**: This should be the default choice for most users, and now `Task` maps naturally to the `@task` decorator.

### What Changed

| Before                                               | After                       | Description                                                 |
| ---------------------------------------------------- | --------------------------- | ----------------------------------------------------------- |
| `AutoTask`                                           | `Task`                      | Auto filesystem targets + serialization (default)           |
| `Task`                                               | `TargetTask`                | Base class introducing typed `target()` targets             |
| `BaseTask`                                           | `BaseTask`                  | Unchanged - minimal core API                                |
| _(new)_                                              | `LoadableTask`              | Abstract base: `BaseTask` + `load() -> T`                   |
| `TaskLoads[T]` = `SubClass[Task[LoadableTarget[T]]]` | `SubClass[LoadableTask[T]]` | Now requires any `LoadableTask` subclass with matching type |
| `task.output()`                                      | `task.target()`             | Renamed for clarity: the target of a task                   |
| `_FunctionTask.result()`                             | _(removed)_                 | Use inherited `load()` instead                              |

### New: `LoadableTask[T]`

`LoadableTask[T]` is a new public abstraction that extends `BaseTask` with a single abstract method `load() -> T`. It is the minimal interface required for composability via `TaskLoads[T]`.

The class hierarchy is now:

```
          BaseTask                    # complete(), run(), requires()
         /        \
LoadableTask[T]    TargetTask[TT]    # load() -> T  /  target() -> TT
         \        /
          Task[T]                    # Combines both (TT = LSFST[T])
```

`Task[T]` uses diamond inheritance to extend both `TargetTask[LoadableSaveableFileSystemTarget[T]]` and `LoadableTask[T]`, so `Task` instances satisfy both interfaces.

### Convenience Methods on `Task`

`Task` gained `load()` and `_save()`, and `TaskLoads[T]` now resolves to `SubClass[LoadableTask[T]]` so `.load()` is available on dependency fields:

```python
# Before
class MyTask(sd.AutoTask[dict]):
    dep: sd.TaskLoads[list[int]]

    def run(self):
        data = self.dep.output().load()
        self.output().save({"sum": sum(data)})

# After
class MyTask(sd.Task[dict]):
    dep: sd.TaskLoads[list[int]]

    def run(self):
        data = self.dep.load()
        self._save({"sum": sum(data)})
```

### `@task` Decorator: New `target_root_key` Parameter

The `@task` decorator gained a `target_root_key` parameter to control which target root from config is used for output:

```python
@sd.task(target_root_key="s3")
def my_task(data: sd.Depends[list[int]]) -> int:
    return sum(data)
```

### Migration Guide

1. **Rename `AutoTask` to `Task`** everywhere:

   ```python
   # Before                          # After
   class MyTask(sd.AutoTask[int]):   class MyTask(sd.Task[int]):
       ...                               ...
   ```

2. **Rename `Task` to `TargetTask`** if you subclass it directly (with custom `target()`):

   ```python
   # Before                                    # After
   class MyTask(sd.Task[MyTarget]):             class MyTask(sd.TargetTask[MyTarget]):
       def output(self) -> MyTarget: ...            def target(self) -> MyTarget: ...
   ```

3. **`TaskLoads[T]` now requires `LoadableTask[T]`** (not `TargetTask`). Both `Task` and bare `LoadableTask` subclasses work. If you have a `TargetTask` subclass that needs to be passed as a dependency, use the explicit annotation:

   ```python
   # Use TaskLoads for most cases (Task and LoadableTask subclasses)
   dep: sd.TaskLoads[MyType]

   # For TargetTask subclasses (rare), use explicit annotation
   dep: sd.SubClass[sd.TargetTask[LoadableTarget[MyType]]]
   ```

4. **Rename `output()` to `target()`** on all task classes:

   ```python
   # Before                          # After
   task.output().load()              task.target().load()
   task.output().save(data)          task.target().save(data)
   def output(self) -> Target:       def target(self) -> Target:
   ```

5. **Replace `.result()` with `.load()`** on `@task`-created instances:

   ```python
   # Before                          # After
   my_task.result()                  my_task.load()
   ```

6. **`BaseTask` is unchanged**.

### Quick Find-and-Replace

For most codebases:

```
sd.Task[    →  sd.TargetTask[     (only for custom target() subclasses)
sd.AutoTask →  sd.Task
.output()   →  .target()
.result()   →  .load()
```

Run the first replacement before the second to avoid conflicts.
