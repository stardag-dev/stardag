# Development Guide

## Project Structure

```
lib/
├── stardag/           # Core SDK library
└── stardag-examples/  # Example DAGs and demos

app/
├── stardag-api/       # FastAPI backend for task tracking
└── stardag-ui/        # React frontend for monitoring
```

## Quick Start

### Install all packages

```bash
./scripts/install.sh
```

Or manually:

```bash
# Install each Python package (creates separate .venv per package)
cd lib/stardag && uv sync --all-extras && cd ../..
cd lib/stardag-examples && uv sync --all-extras && cd ../..
cd app/stardag-api && uv sync --all-extras && cd ../..

# Install frontend
cd app/stardag-ui && npm install && cd ../..

# Install root workspace (for dev)
uv sync --all-extras
```

### Run all tests

```bash
./scripts/test.sh
```

Or via tox:

```bash
tox -e stardag-py311,stardag-examples-py311,stardag-api-py311,stardag-ui
```

## Running the Full Stack

```bash
docker compose up -d
```

This starts:

- PostgreSQL database on port 5432
- API service on port 8000
- Web UI on port 3000

Then run a DAG with API registry:

```bash
export STARDAG_API_REGISTRY_URL=http://localhost:8000
python -m stardag_examples.api_registry_demo
```

View tasks at http://localhost:3000

## Development Commands

### Testing

```bash
# Test specific package
tox -e stardag-py311
tox -e stardag-examples-py311
tox -e stardag-api-py311
tox -e stardag-ui

# Run all Python tests
tox -e stardag-py311,stardag-examples-py311,stardag-api-py311
```

#### Live Modal tests

Modal integration tests come in two tiers. The unit tier (default) uses fakes
and needs no credentials. Modules marked `modal_live` hit a real Modal
workspace (deploy test apps, create volumes, run containers):

```bash
cd lib/stardag

# Unit tier only
uv run pytest tests/test_integration/test_modal -m "not modal_live"

# Live tier — requires Modal credentials; use a personal/dev profile!
STARDAG_MODAL_TEST_PROFILE=<your-dev-profile> \
  uv run pytest tests/test_integration/test_modal -m modal_live
```

Or through tox, which is what CI runs and which defaults to require mode:

```bash
STARDAG_MODAL_TEST_PROFILE=<your-dev-profile> tox -e stardag-modal-live
```

Gating (see `stardag.testing.modal.live_modal_guard`):

- `STARDAG_MODAL_LIVE_TESTS`: `auto` (default: run if one of the two
  variables below is set and the credentials work, else skip — so a bare
  `pytest` makes no Modal call at all), `1` (require: fail instead of skip,
  with or without them), `0` (always skip). The
  `stardag-modal-live` tox env sets `1`, because invoking it _is_ the request
  to run the tier — `auto` would let a missing credential skip everything and
  still exit 0.
- `STARDAG_MODAL_TEST_PROFILE`: if set, live tests are skipped unless the
  active Modal profile matches. Convenient locally, where credentials come
  from a `~/.modal.toml` profile and the name therefore means something.
- `STARDAG_MODAL_TEST_WORKSPACE`: if set, the workspace the credentials
  **actually belong to** must match — resolved from the token itself. Prefer
  this wherever credentials come from the environment rather than a profile,
  CI most obviously. `MODAL_PROFILE` selects a section of `~/.modal.toml`, but
  `MODAL_TOKEN_ID`/`MODAL_TOKEN_SECRET` take precedence over that file and are
  not bound to the profile name, so a profile name asserts nothing there.

Set one of the two whenever you run the live tier, so it can never reach a
shared or production-adjacent workspace by accident.

The ordinary test envs exclude the tier twice over — `-m "not modal_live"`
plus `STARDAG_MODAL_LIVE_TESTS=0`. Both are needed: marker deselection happens
_after_ module import, so without the environment variable a run with either
variable above set still makes a Modal API call per module before deciding
to skip.

##### In CI

`.github/workflows/modal-live.yml` runs the tier against the `andhus` Modal
workspace, asserted via `STARDAG_MODAL_TEST_WORKSPACE`. It is **not** part of
the normal CI run and is
not a required check — it needs credentials, which GitHub does not give to
pull requests from forks.

| When                                                                                                              | Modal environment    |
| ----------------------------------------------------------------------------------------------------------------- | -------------------- |
| A pull request from a branch on this repo, that either touches the tier's paths or carries the `modal-live` label | `ci-pr-<number>`     |
| Manual `workflow_dispatch`                                                                                        | `ci-manual-<run-id>` |
| The weekly schedule                                                                                               | `ci-main`            |

**You do not normally need to do anything.** A pull request touching any of
these runs the tier automatically:

- `lib/stardag/src/`, except `stardag/_cli/` and `stardag/selfhost/` (nothing
  a worker imports)
- `lib/stardag/tests/test_integration/test_modal/`
- `lib/stardag/pyproject.toml` (the dependency list baked into the worker image)
- `tox.ini`, `.github/workflows/modal-live.yml` (the harness itself)

**The `modal-live` label is the manual override**, for a change that touches
none of those and still warrants a live run — a dependency bump, a hunch. The `Decide what to run` job logs which rule applied and
why, so a surprising skip is one click to explain.

The schedule is weekly rather than nightly, and it is not there to catch
regressions in merged code — the automatic trigger does that. It is there for
the one signal no commit produces: drift underneath us. `test_live_semantics.py`
pins Modal _platform_ behaviour, and rebuilt images re-resolve dependencies;
both change with time rather than with commits.

Each run gets its own Modal environment, and deleting that environment removes
the apps, volumes and dicts inside it — so the tier can leave its fixed-name
objects (`stardag-testing`, `stardag-testing-app`, ...) exactly where they are
without concurrent runs colliding. A concurrency group serialises runs sharing
an environment name, which is what makes those fixed names safe.

A run deletes its environment when it finishes, except when it is cancelled:
a push cancels the previous run, which must not delete the environment its
successor is already using. A run cancelled by hand has no successor, so its
environment is collected by the `Sweep stale Modal environments` job instead —
once the PR is closed, **or** while it is open as soon as no run of this
workflow for it is live (any status but `completed` counts as live, and an API
error keeps the environment). The cancelled run's own sweeper does this as soon
as its tier has stopped. Its comment in `modal-live.yml` explains why deleting
an open PR's environment is safe.

**What the tier does and does not cover.** It exercises Modal _execution_:
real containers, detached spawn and re-attach, retries, cancellation, timeout
semantics. It does _not_ exercise registry interaction — the registries in
these tests are `NoOpRegistry` subclasses, so claim arbitration and reactive
wake-ups are simulated in-process rather than checked against the real API.
Registry behaviour is covered separately by `app/stardag-api`'s own suite
against Postgres, and the crossing between the two by the registry-live tier
below.

#### Registry-live tests

The tier above runs real Modal workers against fake registries. The API's own
suite runs a real registry with no Modal. **Neither covers the crossing** — a
real worker reporting to a real registry over the network — and that crossing
is not a detail of reactive scheduling, it _is_ reactive scheduling: the
worker writes status, the registry flags wake candidates, and the worker
spawns the next tick when no scheduler is live.

`integration-tests/tests_registry_live/` covers it, by deploying a registry
for the run. What the scenarios there assert:

| Scenario                         | The question it answers                                                                                   |
| -------------------------------- | --------------------------------------------------------------------------------------------------------- |
| `test_reactive_e2e`              | With nothing resident anywhere, does a worker spawn the next tick?                                        |
| `test_claim_race`                | Two builds want one task; does the registry let exactly one run it?                                       |
| `test_cross_build_wake`          | A blocker finishes in one build — is a different, dormant build woken?                                    |
| `test_wake_storm`                | Several dormant builds flagged at once — is each woken _once_, not once per notifier?                     |
| `test_limit_slot_wake`           | A concurrency slot frees — is the build queued on it woken, though it shares no task?                     |
| `test_suspended_blocker`         | A task suspended on dynamic children holds no claim. Is it waited on rather than reset?                   |
| `test_failed_blocker`            | A shared task _failed_. Is that left alone as a result, rather than reset?                                |
| `test_watchdog_sweep`            | Does one sweep spawn a tick per build and return in seconds?                                              |
| `test_wide_fan_out`              | A layer wider than one pass may spawn — throttle, or stall?                                               |
| `test_scheduler_lease_live`      | Does the lease serialize on real Postgres, and lapse on the real clock?                                   |
| `test_reconcile_unspawned_claim` | A tick dies between claim and spawn — is the claim ended `lost` and re-driven, long before its TTL?       |
| `test_reconcile_unreported_end`  | A worker's call returns without reporting its end — is it completed under that execution, not re-run?     |
| `test_reconcile_retried_attempt` | A failed attempt goes unreported and Modal retries it — does a probe read it running, and nothing end it? |
| `test_yield_over_the_chunk_cap`  | A yield of ~2.5 registration requests into the sealed plan — does it register and run?                    |

The v2 design's scenario checklist (`docs/design/registry-v2/design.md`)
names a test tier per scenario; the `live` rows each have a module named
after the scenario id (the must-still-hold scenarios above keep their
names). `plan.md`, I10, holds the mapping and each one's status.

| Scenario             | The question it answers                                                                        |
| -------------------- | ---------------------------------------------------------------------------------------------- |
| `test_s1_*`          | Two scopes shape one completion differently — is it run once, from the claimant's own body?    |
| `test_rollover` (S3) | A redeploy mid-build — does the build follow the live deployment?                              |
| `test_s5_*`          | A completed target is deleted — does the next build observe it, invalidate, and re-run it?     |
| `test_s6_*`          | A redeploy of unchanged code — a new scope, and nothing runs twice?                            |
| `test_s7_*`          | An old deployment's worker yields after the switch — accepted, and restarted on new code?      |
| `test_s8_*`          | Two settings scopes share a completion — one `task`, two instances, one execution?             |
| `test_s14_*`         | A resume under new settings — a new plan in the same build, completions reused?                |
| `test_s20_*`         | New code changes a root's id — is the build failed rather than silently re-planned?            |
| `test_s21_*`         | A worker dies unreported — is its lapsed claim taken over, its ledger row left unended?        |
| `test_s22_*`         | The yielding build is cancelled — does a scope-mate's closure admit the children and run them? |
| `test_s24_*`         | Two instances of one completion in one scope — do they (correctly) not share yields?           |
| `test_s26_*`         | A local driver with Modal workers — does it plan under the app's current deployment?           |
| `test_s33_*`         | Two new deployments roll one build over — is the older one's seal refused?                     |
| `test_s37_*`         | A deploy whose activation never landed — do its ticks stand down until the record is re-sent?  |

**Several apps are deployed, not one.** `registry-live-dag` runs everything
except the scenarios that drive a watchdog sweep: the sweep itself gets
`registry-live-watchdog` to itself.
The sweep lists running builds scoped by _reactive app name_, so a sweep
driven against the shared app would spawn ticks for whatever else was
running at that moment — waking the dormant builds that four other
scenarios assert cannot be woken by anything but the mechanism they test.
They would not fail; they would quietly stop meaning anything. The
environment stays shared, because it is the unit of teardown; only the app
name separates them, and the image is identical so the extra deploy is
seconds. A third, `registry-live-lapse`, exists for the same reason: a
lapsed claim flags nothing, so once no tick is alive to take it over,
S21's recovery is a watchdog sweep, which must reach that scenario's
builds and no one else's. S37 needs no fourth
app: it already deploys its own per-scenario rollover app
(`registry-live-s37-late-record`), and its watchdog sweep runs against
that one, isolating it the same way without a separate deploy. A fourth,
`registry-live-reconcile`, owns the reconciliation scenarios: its
`container_setup` installs their faults (`registry_live/faults.py`: a tick
that dies between a claim and its spawn, a worker whose end report is
withheld, and a failed attempt whose failure report is withheld, each for one
task class only), and their recovery, like S21's, may be a watchdog sweep.
It also declares a third worker, `retrying`, with Modal `retries` set, for
the scenario asking what a probe reads while Modal retries a call.

**The rollover scenarios deploy an app each**, several times, under several
code ids (`_rollover.ROLLOVER_APP_NAMES`): a deploy moves every running
build of its app to the new code, so two of them sharing an app would roll
each other over. The deploying process names the app through
`REGISTRY_LIVE_ROLLOVER_APP_NAME`; provisioning does not own those apps, but
the log dump collects them.

**A task that must stay RUNNING while the scenario acts holds on a gate**,
not on a sleep sized to outlast the act (`registry_live/_gates.py`). The body
holds until the scenario releases the gate — after the redeploy, after the
second build's yield — polling a `modal.Dict` in the run's environment, with
the old sleep as its upper bound, so a lost release costs time and never
correctness. Each hold's outcome is printed at the scenario's teardown, and one
that ran to its bound is flagged. Changing a gated task's fields changes the
deployed apps' task classes too: after editing `tasks.py` (or
`reconcile_tasks.py`), re-run `provision up` so `registry-live-dag` and
friends carry the new code, or a scenario triggering on them fails its
bootstrap.

**Each scenario declares a budget** (`pytest.mark.budget(seconds)`), which
orders the collection so xdist starts the long ones first — planned against a
model of `--dist load`, which hands each worker two consecutive items up front
(`registry_live/_ordering.py`) — and which the run's summary prints against the
actual time, flagging overruns.

**The registry runs its own Postgres inside its own Modal container.** There
is no database account to create, nothing to provision and nothing to clean
up: `modal environment delete` takes the API, the database, the worker app,
the target-root volume and the API-key secret in one call. Migrations run from
scratch on every container start, which is a check the deployed path never
performs.

The price of that is that the container holding the database must not be
replaced mid-run, because a recycle loses the whole database rather than some
rows — and every scenario then fails in ways that read as scheduling bugs.
`min_containers=1`, an explicit CPU/memory request and `nonpreemptible=True`
are the prevention; the boot nonce on `/_harness/boot` is the detection,
checked after every scenario, so a recycle is one sentence naming the cause
instead of a debugging session. The last of the three came from reading the
container's log: every recycle of 2026-10-28 was Modal _preempting_ it, which
no resource request prevents (STA-168). Only the registry is non-preemptible;
the workers stay preemptible, since surviving preemption is part of what the
scenarios test.

**A lost answer is retried where it happens, first.** The registry answers in
well under a second, and yet a call from the runner or a worker sometimes gets
no complete answer at all — no headers in time, a body that stalls or is cut
short, a 500 page from Modal's web proxy. The SDK sends such an exchange again
(up to three retries, with a warning each time), and so do the harness's own
reads; the tier sets the client timeout to 10 s rather than the SDK's 30 s,
because a call that has waited ten has lost its answer rather than being slow.
Those retries are counted, and CI annotates the count on every run, green or
red (`Registry exchanges retried`), so the class stays measured after it
stopped failing scenarios.

**A recycled container is retried, and nothing else is.** CI re-runs the
failed scenarios — re-provisioning first, since the replacement container's
database is empty — when and only when that boot nonce changed. A scenario
that failed on its own merits is never retried. Locally the marker is not
written and the assertion message tells you to provision again. The
alternative, PGDATA on a Modal Volume, was considered and rejected;
`record_recycle` in `_harness.py` carries the reasoning.

The recovery covers each place a recycle can land, because each once ended a
run red with the recycle already identified (STA-168):

- **During provisioning**, `provision up` compares the boot id read when the
  registry first answers with the one at the end, or at a failure, and
  provisions again if it changed — up to three times in all, and for no
  other failure. The symptom it replaces is a proxy 500 ("function was
  terminated by signal") and then `InvalidAPIKeyError` from a deploy's
  activation call, before any scenario ran.
- **During the first attempt**, the retry described above.
- **During that retry**, one more re-provision and re-run of what failed
  again, keyed on the retry's own marker. A transport fault is still retried
  once only.

**A transport fault that survives the client's retries is the second
retryable failure, and the list ends there.** A request that never received a
complete HTTP response says nothing about the code under test. CI re-runs
**only the scenarios that failed** (`pytest --last-failed`), without
re-provisioning since the stack is intact, and emits a workflow warning, so
occurrences are counted rather than silenced. Strictly a transport fault — a
timeout, a network error, or a body cut short: an assertion failure and an
HTTP error status are real results and fail immediately.
`_diagnostics.transport_timeout` states both exclusions, and
`tests/test_registry_live_diagnostics.py` holds them.

**Read the phase before concluding what was lost**, because it is recorded and
it is not always the same thing. Fixtures here talk to the registry at both
ends of a scenario — `slot_limit` sets a concurrency limit before and deletes
it after — so a timeout in `setup` means the scenario never started, one in
`call` means no assertion was reached, and one in `teardown` can follow a body
that passed and proved exactly what it set out to. Every marker line, record
filename and record body carries it.

**A failure that is not a timeout forbids the retry, whatever phase it came
from.** One exemption exists and it is by type, not by phase:
`RegistryContainerRecycled`, which is the recycle case and has a recovery of
its own. A fixture failing to clean up is a real failure and ends the run.

**On a PR run, the first real failure stops the run** (STA-172). The tier has
one slot, and a run already decided red used to hold it until its slowest
scenario finished — ten minutes and more, with every queued PR waiting. Now
the first failure that no retry could rescue stops anything more from
starting; the scenarios already running finish, since they are paid for and
their logs are evidence, and the run ends red with no retry. Both decisions
read one function, `_diagnostics.failure_class`, so the stop and the retry
cannot disagree about what is retryable:

| First attempt meets                                         | PR run                                          | Weekly or hand-run bare ref |
| ----------------------------------------------------------- | ----------------------------------------------- | --------------------------- |
| A real failure, any phase (assertion, HTTP status, XPASS …) | Stops now; in-flight scenarios finish; no retry | Full sweep; no retry        |
| Only transport faults and/or a recycle                      | Continues, then the `--last-failed` retry       | The same                    |

The run's annotation (`Registry-live stopped at the first real failure`) and
the `Registry-live tier` status name the scenario and phase it stopped at, and
the diagnostics artifact carries it as `stopped-at-real-failure`. Only the
first attempt stops early: a retry runs only what failed, so it is short, and
stopping it could leave a scenario unrun that it owed a result. If a run that
stopped also identified a recycle, the recycle still wins — it explains the
failure — but the retry then runs the whole tier, because `--last-failed`
would never start the scenarios the stop skipped.

**Why the stop needs the workers, not just xdist's controller.**
`LoadScheduling` hands every worker its items up front — about two each in
this tier, so everything is on a worker before the first scenario ends — and
a controller-side stop (or `--maxfail`) only queues a shutdown _behind_ them.
So the worker that failed stops itself and drops a stop file, which every
worker checks before starting its next item; the controller writes it too.
`registry_live/_stop_early.py` carries the mechanism, and
`tests/test_registry_live_stop_early.py` proves it with a real `pytest -n 2`
over dummy scenarios. It is enabled by `STARDAG_REGISTRY_LIVE_STOP_AT_REAL_FAILURE=1`,
which CI sets on PR runs; locally it is off unless you set it.

**The `registry-live-fail-fast` label is still there, for iterating.** It is
blunter: it stops at the first failed scenario of _any_ kind, retryable
included, kills the run without waiting for in-flight scenarios, and skips the
retry — so a red run hands over its logs in minutes. Remove it before the
final run, since it trades the retry away.

**On a timeout the harness probes `/_harness/boot` before the scenario gives
up.** It returns a closure variable and touches no database, so a probe that
does not answer, or takes seconds to, means the container itself is not
serving — that is hypothesis A, identified outright.

**A prompt answer refutes A and establishes nothing else**, which is worth
stating flatly because the first version of this claimed otherwise. It read a
fast probe as proof that the _database_ path was blocked and named the
registry's locking as the lever; the endpoint it asks touches no database, so
it answers exactly as fast whether the timed-out handler was slow or its
response was produced and lost. The run that first exercised it served 6257
requests with a maximum handler time of 460 ms, so the verdict was contradicted
by evidence in its own artifact (STA-92). The label for that case is
`CONTAINER SERVING` — an observation, not a hypothesis.

**What separates the remaining hypotheses is the access log**, and the join is
a separate pass because the log is not readable from inside the run. After the
dump, `diagnose.py` reconciles each timeout's JSON sidecar with the registry's
own account of that request, writes `verdicts.txt`, and — on a runner —
emits the verdict as a `Registry-live verdict` annotation next to the retry
warning it explains, so the run summary says what the timeout was and not
only that there was one:

| What the log shows for the timed-out request    | Verdict                                       |
| ----------------------------------------------- | --------------------------------------------- |
| Seconds inside the handler                      | **B** — the database path; a product signal   |
| Fast handler, long total: it sat queued         | **A** — a starved container                   |
| Served in milliseconds, or never logged at all  | **C** — the server was not what took the time |
| Anything, but the log misses part of the window | **no verdict** — a gap, not evidence          |

C is a positive finding rather than a fallback, and it is what the live data
shows: the traceback ends in `httpcore._receive_response_body`, so the
response head arrived and the body did not.

**Three rules the pass follows, each learned by getting it wrong.**

A probe that found nothing serving is never overturned by a later reading of a
log — a direct observation outranks an inference, and the log would be quiet in
exactly that case.

A positive verdict says how many requests matched: paths that create a resource
carry no id, twelve workers issue them at once, so a slow line in the window is
a candidate rather than an identification.

**A and B rest on a line that is present; C rests on nothing in the window
being slow.** So truncation cannot touch the first two and withdraws the third:
if the dump's oldest line falls inside the lookback, the answer is `no verdict`
even though rows were found, because "none of the ones I can see was slow" is
not the claim C makes. So the coverage check never pre-empts a positive
finding: with rows in hand it runs after B and A, and it runs first only when
there are no rows at all — where there is nothing for it to suppress.

**Both callers share one decision function**, which is the point of it
existing. They were separate, and the copy used when the exception carried no
request had grown only a B branch — so a queued row produced C there and A on
the other path: two verdicts for one set of facts, the wrong one being a C.
The wording still differs by how much is known; the decision does not.

**Everything a red run should be diagnosed from is uploaded as one artifact**,
`registry-live-diagnostics-<attempt>`. That is not a convenience: `modal
environment delete` takes the registry container, the scenario apps and every
line they logged, minutes after the run goes red, and three separate
occurrences were diagnosable only because somebody happened to pull the logs
by hand while the other tier was still running. The artifact holds both marker
files, one record per timeout with its boot probe — plus a JSON sidecar of the
same facts, which is what the join reads, so rewriting a sentence in the record
cannot silently break it — `verdicts.txt`, each attempt's pytest output, and
`modal app logs` for every app — the registry, the three provisioned scenario
apps and the ones the rollover scenarios deploy for themselves — with
timestamps and container ids. The
registry's access log reports `duration` and `execution` separately per
request, which is the line-level form of the same question — time spent queued
against time spent in the handler.

**The workflow and the code it runs come from different commits.** For a
`pull_request` event GitHub takes the workflow file from the merge ref, while
this job checks out the PR's own head on purpose. A branch not rebased since
the instrument landed therefore runs the markers, retry and log dump against a
tree that has none of the code behind them — which once reported "no scenario
reported a transport timeout" for a run holding two of them, and failed the
dump with `invalid choice: 'logs'`. A step checks the checkout up front now and
says "not measured" rather than "measured and found nothing"; the fix is to
rebase.

It checks the **three capabilities separately** — the classifier, the log dump
and the verdict pass — because they landed in different PRs and a single
boolean over them fails the wrong way: a branch carrying the classifier but not
the verdict join would be treated as having neither and would lose its Modal
log dump, which is the most useful thing in the artifact and a capability that
branch has. Each consumer is gated on what it actually calls.

Locally none of that is configured and the record is printed to stderr
instead. `provision logs --output-dir <dir>` is the log dump on its own, and
`python -m stardag_integration_tests.registry_live.diagnose --dir <dir>` runs
the verdict pass over any directory holding a `registry.log` and some records —
including one downloaded from a CI run with `gh run download`.

Both retries are counted as workflow annotations, titled
`Registry transport fault` (`Registry transport timeout` before 2026-09-26)
and `Registry container recycled`, and the exchanges the clients absorbed as
`Registry exchanges retried`, so the rate is a query rather than a memory:

```bash
gh api repos/stardag-dev/stardag/actions/runs/<run-id>/jobs \
  -q '.jobs[] | select(.name=="Registry-live tier") | .check_run_url' \
  | xargs -I{} gh api {}/annotations \
      -q '.[] | select(.annotation_level=="warning") | .title'
```

The job's own `check_run_url` rather than its `id`: the two happen to be equal
for Actions today, and nothing says they must stay so.

A transport timeout during **collection** is annotated as `Registry transport
fault at collection`, and is recorded, probed and counted like any other under
the phase `collect` — but not retried. Every scenario module runs the guard at
import, the guard has already retried four times before giving up, and the
tier's retry over the same condition would be a second layer owning it.

If the rate does not fall once a cause is found and fixed, the answer is to
escalate — never to widen what the retry accepts.

##### Running it against your own Modal account

You need Modal credentials and nothing else. Everything lands in a Modal
environment named after your checkout, so several worktrees can each have
their own stack at once:

```bash
export MODAL_PROFILE=<your-dev-profile>

# Bring a stack up: ~30s against a warm image cache, ~90s cold.
uv run --project integration-tests --python 3.12 python \
  -m stardag_integration_tests.registry_live.provision up

# Run the scenarios (concurrently).
tox -e registry-modal-live

# ...iterate on a scenario against the same stack, as often as you like...

# Throw the whole thing away.
uv run --project integration-tests --python 3.12 python \
  -m stardag_integration_tests.registry_live.provision down
```

**`--python 3.12` is not optional.** Both Modal images take their Python
from whatever interpreter serializes their functions, and the tox env pins
3.12 (`basepython`, `UV_PYTHON`). Provisioning under a different
interpreter — which `uv` will happily pick, since the project only requires
`>=3.11` — deploys functions one minor version cannot unpickle, and the
container dies with `Runner segmentation fault (SIGSEGV), exit code: 139`,
no traceback, leaving a build that looks empty. It also rebuilds the venv on
every alternation between the two commands.

`provision stop` is the middle option: it stops the deployed apps but keeps
the environment and its warm image layers, so the next `up` is still fast.
Worth it if you are done for the day but not done with the branch — the
registry pins `min_containers=1`, so a deployment left up keeps a container
warm indefinitely rather than scaling to zero.

`provision` names the environment `dev-<checkout-directory>` — so a worktree
at `worktrees/my-feature` gets `dev-my-feature`. Pass `--modal-env` to
override. It refuses any name outside the `dev-` and `ci-` prefixes: deleting
a Modal environment is irrevocable and takes everything inside it, and the
workspace may well also hold deployments you care about.

**Keeping the stack between runs is the point.** Provisioning is the slow
part; re-running one scenario against a live stack takes seconds. Tear it down
when you are done with the branch, not after every run.

Set `STARDAG_MODAL_TEST_WORKSPACE` if you want provisioning to assert which
Modal account it is about to build in — resolved from the token, not from a
profile name.

##### Concurrency, and turning it off

The scenarios run concurrently (`-n 16`, sized against their budgets; see `tox.ini`). They
are almost entirely sleep — each waits on Modal containers it does not own —
so running them together costs little more than running the longest, and the
tier's runtime is the length of its slowest scenario rather than the sum of
its parts. They share one registry container, which serves them concurrently,
and each salts its own task ids.

Measured: **~3.5 minutes** for the thirteen tests, plus ~40s to provision.
The bound is `test_suspended_blocker` at ~200s — it has to hold a task
RUNNING long enough for a second build to register against it, then
SUSPENDED long enough for that build to tick while it is.

**Wait on a state, never on a clock.** Every scenario here rests on an
ordering — a second build registering while a task is still RUNNING, a tick
landing while one is SUSPENDED — and a `sleep` sized for that window is wrong
in both directions. It is wall clock on every run, and on the one run where
Modal is slow to start a container it silently produces the situation it was
meant to prevent: a scenario that still passes while testing something
weaker. `_wait.wait_for_task_status` is the alternative, and where a window
is a guess about infrastructure rather than about scheduling, the scenario
asserts the ordering actually held and says which constant to raise if it
did not.

The rule survives even where the thing under test _is_ a clock. The scheduler
lease expires, so `test_scheduler_lease_live` cannot avoid timing — but it
waits on the expiry rather than asserting at an instant, and it asks anything
that must hold _while_ a lease is live of a lease with ten minutes left, never
of the five-second one that is about to lapse. That distinction is the
difference between a test and a bet on latency: the earlier form asked "is a
competitor refused?" one round trip into a five-second lease, and on a loaded
runner the round trip outlived the lease, so a correct answer was reported as
a failure on somebody's unrelated PR.

**Assert on durable state, never on a report from a process that can be
preempted.** The sibling rule, and the one with teeth: a tick summary, a
worker's self-report and an in-memory counter are diagnostics; the registry
is the evidence. A scheduler tick can be killed at any moment, so
`assert any(s.get("rolled_over") for s in summaries)` tests the absence of a
_report_ and concludes the absence of the _behaviour_ — and those come apart
exactly when it matters. A tick rolled a build over on 2026-09-21 and was
preempted 53 seconds later; the rollover was correct and the scenario failed
in the same words a genuine rollover regression would have produced. That is
the cost: not the flake, but that a real regression then reads as the known
flake. `test_rollover` now asserts that _this build_ is scoped to the new
code, that edges exist under it, and that the deployments record names it
current — none of which needs a reporter to survive — and prints what the
ticks said underneath, as a diagnostic.

The direction matters, and it is the whole of how to apply this. Requiring a
_good_ report to be present fails when the reporter dies. Requiring a _bad_
one to be absent can only fail on evidence that really exists, so
`assert not any(s.get("outcome") == "rollover_failed" ...)` stays. When the
durable substitute is not obvious, it is usually the task event log:
`test_interruption_classification` asks for a `task_started` recorded after
the `task_interrupted` rather than for a tick's `interruptions_restarted`
count, which says the same thing and survives the tick that did it.

**A truncated trail cannot answer a counting question in either direction,
so counts come from the event log.** This is the correction to a rule that
briefly said the opposite. Losing a tick's summary lowers any sum read from
the trail, so an exact count fails for a reason that is not the code's — and
relaxing it to `<=` is _worse_, not safer: the missing summary is exactly
where a duplicate spawn would have been recorded, so the ceiling passes
**because** the evidence is gone. A one-directional argument (an under-count
cannot breach a ceiling) rules out false failures and says nothing about false
passes; both have to be ruled out before a weakened assertion is honest.

The way out is that the thing being counted usually _is_ durable, and the
harness was asking the wrong witness. A tick records a `task_started` once
`submit_detached` has returned, carrying the backend's reference for the call
it just created — so the registry holds one ref-bearing row per execution
actually submitted, written before the container reports anything and
therefore immune to the tick dying on the way home.
`_events.spawned_executions` counts **distinct `executor_ref`s** per task, and
every spawn assertion is `== N` strict against it.

Both halves of "distinct ref-bearing" carry weight, and each was got wrong
once before it was got right. _Distinct_, because the SDK retries a POST whose
response was lost and the API deliberately appends a second row for it — two
rows naming one call are one execution. _Ref-bearing_, because **a granted
claim is not a spawn**: the claim is taken first and the submission can still
fail, in which case the tick records a task failure and never increments
`spawned`, while the claim row sits there looking like an execution that never
happened. The ref only exists once there is a call to name, so counting refs
excludes that case by construction rather than by a special case.

**What genuinely has no durable record is skipped, and the skip is counted.**
A tick self-healing a completion, a concurrency-limit denial and a tick
finding the lease held are reported nowhere but the trail. For those,
`_wait.require_complete_trail` returns no answer when the terminal tick never
reported: `pytest.skip` with a reason, plus a marker CI counts the way it
counts transport-timeout retries. A skip that nobody counts is how a tier
quietly skips its way to green; a counted one is a measurement.

**Run the full tier in CI, not locally.** A local run deploys into the same
Modal workspace CI uses, so it contends with whatever checks are in flight —
and contention is the leading unexplained variable behind this tier's red
rate. Verifying locally to protect CI makes CI less reliable, for you and for
everyone else with a PR open. Push and read the `Registry-live tier` check;
when it goes red the diagnostics artifact is downloadable, so a CI red is as
diagnosable as a local one. Keep local stacks for what they are good at:
iterating on one scenario by name (`tox -e registry-modal-live -- -n0
tests_registry_live -k <name>`), harness work that needs a stack, and forcing
a branch CI cannot reach. Tear one down as soon as it is done.

**The tier is serialised workspace-wide, and it queues rather than drops.**
One run peaks at a realistic 45–65 Modal containers, with an upper bound near
115 and no `max_containers` on any scenario worker or tick function. The
`andhus` workspace caps at **100 concurrent containers** and also carries every
developer's `dev-<checkout>` stack and the self-hosted deployment — so two tier
runs do not fit, and on 2026-09-22 the limit was reached (STA-91).

It used to be serialised by a job-level concurrency group, and that was the
trap: GitHub keeps at most **one running and one pending** job per group, and a
third request cancels the pending one. With N PRs in flight, N−2 were dropped
as logless `cancelled` checks, and every re-trigger could be dropped the same
way (STA-138). So the queue now lives in a commit status instead, in three
parts:

| Part                                    | What it does                                                                                                                                                                               |
| --------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `modal-live.yml`, `queue-registry-live` | On a PR that touches the tier's paths, posts a pending `Registry-live tier` status (`Queued …`) on the head and dispatches the selector. Takes seconds; holds no runner while waiting.     |
| `registry-live-dispatch.yml` (selector) | Admits the oldest queued heads into free slots and dispatches the runner for each. Any selector run does the whole job, so its own group dropping one loses nothing. Hourly as a backstop. |
| `registry-live.yml` (runner)            | Runs the tier for one head in one slot, in its own `ci-rl-<run-id>` environment, posts the verdict as the same status, tears down, and dispatches the selector again.                      |

What that means in practice:

- **The result is the `Registry-live tier` commit status on the PR**, not a
  job in the PR's `Modal Live Tests` run. While queued it links to the
  selector's runs, whose summaries list the queue; once running it links to
  the runner.
- **Re-running or pushing just queues again**, and cannot knock anyone else
  out. A head that is already queued or running is not queued a second time:
  that would lose its place, or be answered by the run in flight anyway. A push supersedes the queued head; a runner that finds the head moved
  reports `Superseded` on the old SHA and runs nothing.
- **The runner is dispatched on the PR's own branch**, so the tier's workflow
  and the code it tests come from the same commit, and a PR that edits the
  tier runs its own edit. A branch older than `registry-live.yml` falls back
  to the default branch's runner, which checks the head out by SHA.
- **The weekly run goes through the queue too.** The selector's Monday
  schedule queues the default branch's head, under a status context of its
  own (`Registry-live tier (weekly)`), and the runner tests it in the
  permanent `ci-main`. A schedule on the runner itself would join a slot's
  concurrency group unannounced and could cancel a PR runner already admitted
  into the pending position.
- **To run it by hand**, dispatch the selector, not the runner: a hand-run
  runner can take a slot the selector believes is free. A runner dispatched
  with no `pr` input tests the ref it was dispatched on (the `serial` input
  lives there too).
- **More than one at a time** is the repository variable
  `REGISTRY_LIVE_SLOTS` (default 1). Each runner's concurrency group is keyed
  by its slot, so the group stays as a safety net under the selector. Raising
  it is a capacity decision: it needs the arithmetic above to close, by a
  per-run container bound or a workspace with room.

The state machine, and the reasons for each edge, are in
`integration-tests/src/stardag_integration_tests/registry_live/_queue.py`.

**Take a precondition from the constants only where the arithmetic closes.**
`test_reactive_e2e` spawns its own work, so a tick that lingers for a fixed
window once idle must go before work that outlasts it —
`assert_dormancy_is_forced` asserts exactly that, and no container is slow
enough to break it. The other three wake-up scenarios wait on a task **another
build already started**, where the constant is the task's total runtime and
the quantity that matters is what remains when the waiting build's tick
begins. Comparing the constant there lets a slow bootstrap leave the build
resident through the completion while `75 > 15` still looks reassuring, so
`assert_remaining_work_outlasts_linger` measures the remainder from the
registry's record of the start, at the moment the waiting build is triggered.

**`wait_for_terminal` no longer fails on a missing final summary.** Its wait
stays — the read-before-report race is real, and without it every counter read
below is short by a tick. But 15 of the 18 scenarios call it, so raising there
meant a tick preempted between writing the build's terminal status and
reporting its summary reddened whichever scenario was unlucky, after ninety
seconds, with a message that reads like a scheduling defect. It now warns,
records the trail as possibly truncated, and returns; `trail_may_be_truncated`
lets a failure message say so.

**A build re-flagged after its tick ended is eligible again at once.**
`wake_candidates` hands a flagged build out at most once per 120s window, and
until STA-34 the window outlived the tick it had spawned: a build re-flagged
after that tick exited waited for the window to lapse, and then for someone
to drain. In the full concurrent tier another scenario's tick did (drains are
not scoped to the caller's build), so such a scenario passed there and hung
under `-n0`, or in a retry that re-ran it alone. Releasing the scheduler lease
now consumes the hand-out, so only the stretch between a hand-out and its tick
taking the lease is collapsed — which is what the window is for. Eligible is
not delivered: the next drain hands it out, which is usually the one the
flagging write itself triggers. A tick that dies without releasing still
leaves its hand-out the full window.

**When something fails, run them one at a time.** A shared registry and
interleaved logs make a low-level failure much harder to read:

```bash
tox -e registry-modal-live -- -n0 tests_registry_live -k cross_build_wake
```

Note the path is repeated: `--` replaces tox's default posargs wholesale, so
passing only flags would drop it. In CI the same switch is the `serial` input
on `workflow_dispatch`.

##### Gating

`STARDAG_REGISTRY_LIVE_TESTS` is on or off, with no `auto` in between —
unlike the Modal tier, which can cheaply ask "are there credentials?" and skip
politely. Here there is nothing to detect: the registry does not exist until
this tier deploys one, so "detect and decide" would mean building the stack in
order to find out whether to build it. The tox env sets it, and the tier lives
outside the project's default `testpaths`, so neither a bare `pytest` nor a
bare `tox` can reach it.

When it is on, the guard asserts — at module import, so a misconfiguration is
a collection error rather than a scenario that quietly ran against nothing:

- the resolved registry is a real `APIRegistry`, not a `NoOp` (with no
  registry configured the SDK falls back to one, and the scenarios would pass
  having checked nothing);
- it is **this session's deployment**, by URL. The type check alone is not
  enough: a production registry is a perfectly real `APIRegistry`, and these
  scenarios trigger builds, race claims and cancel things;
- it answers an authenticated request, made through the registry's own
  client, so the credentials are proven rather than assumed.

The SDK is configured from `STARDAG_API_URL` / `STARDAG_WORKSPACE_ID` /
`STARDAG_ENVIRONMENT_ID` / `STARDAG_API_KEY` rather than a profile, and that
matters more than it looks: profile resolution reads `~/.stardag/config.toml`
_and_ walks the working directory's parents looking for one, so a checkout
under your home directory finds your real config several levels up.

##### In CI

The same workflow runs both tiers, decided separately, into the same
per-run Modal environment. A change under `app/stardag-api/`,
`lib/stardag/src/` or `integration-tests/` triggers this one. Unlike the
Modal tier it keeps `_cli/` and `selfhost/`, because the post-deploy wiring
the harness reuses — login, workspace resolution, minting the API key and
pushing it as a Modal secret — lives in `_cli/_selfhost_connect.py`.

Both tiers match the SDK's whole source tree rather than a list of its
packages, because the task model is what crosses the Modal boundary, and it
reaches `_core/`, `base_model.py`, `target/`, `config/` and more from a
worker. A list once let a `base_model.py` change that made every by-value
task unpicklable merge without either tier running. Teardown is its own job that waits for
both tiers — sharing an environment means whichever finished first would
otherwise delete the other's stack out from under it.

### Linting & Formatting

```bash
tox -e pre-commit
```

### Type Checking (pyright)

```bash
# Type check specific package
tox -e stardag-pyright
tox -e stardag-examples-pyright
tox -e stardag-api-pyright
```

Note: pyright currently has pre-existing errors and is excluded from CI.

### Full CI Check

```bash
tox
```

#### A conflicting PR gets no new CI, and `gh pr checks` can still read green

`ci.yml` and `modal-live.yml` trigger on `pull_request`, which GitHub runs
against the PR's merge ref. While a PR conflicts with its base that ref does not
exist, so **neither workflow starts**: a push to a conflicting PR queues no run,
creates no check, and nothing says so. CodeQL and the Copilot review still
report, because they do not depend on the merge ref — so for a head pushed while
the PR conflicts, `gh pr checks <n>` lists only those and reads all green, for
code nothing has tested. (If the conflict arose later, from a change to the
base, the head keeps whatever checks it got before; they tested it against the
old base.)

Before trusting a green `gh pr checks`, check that the PR can merge:

```bash
gh pr view <n> --json mergeable -q .mergeable   # CONFLICTING: no new CI until resolved
```

Resolve the conflict against the PR's own base branch (merge or rebase on it —
usually `main`, but not for a PR targeting a feature branch) and push; CI then
runs on the new head. This is not a merge-safety hole: GitHub does not merge a
conflicting PR, and branch protection on `main` requires the `Lint`,
`Test Python`, `Integration Tests` and `Test Frontend` checks, which a head
pushed while conflicting never gets. The cost is false confidence, not an unsafe
merge. It is documented rather than fixed because a check that goes red on a
conflict would have to come from a `pull_request_target` job or a scheduled
sweep, and that machinery and its risks are not worth a bounded failure mode.

## Frontend Development

```bash
cd app/stardag-ui
npm run dev      # Start dev server (port 5173)
npm test         # Run tests
npm run build    # Production build
```

The dev server proxies `/api` to `http://localhost:8000`.

## Authentication for Local Development

When developing locally against the docker compose stack, you need to authenticate the SDK with the API service.

### Setup

1. Start the full stack (includes Keycloak identity provider):

```bash
docker compose up -d
```

2. Access the web UI at http://localhost:3000 and create an account or log in.

3. Install the CLI:

```bash
cd lib/stardag
uv sync --extra cli
```

### Authentication Methods

**Method 1: Browser Login (recommended for interactive development)**

```bash
uv run stardag auth login
```

This opens your browser to Keycloak (http://localhost:8080). After login, tokens are stored in `~/.stardag/credentials.json`.

Check your auth status:

```bash
uv run stardag auth status
```

**Method 2: API Key (for scripts/automation)**

1. Log in to the web UI at http://localhost:3000
2. Go to Organization Settings > API Keys
3. Create a new API key for your workspace
4. Set the environment variable:

```bash
export STARDAG_API_KEY=sk_your_key_here
```

### Sanity Check

After authentication, verify the setup works:

```bash
# Check auth status
uv run stardag auth status

# Run the demo script to test API registry integration
cd lib/stardag-examples
export STARDAG_API_URL=http://localhost:8000
uv run python -m stardag_examples.api_registry_demo
```

You should see tasks appearing in the web UI at http://localhost:3000.

### Logout

```bash
uv run stardag auth logout
```

## Releasing the Server

The server (Registry API + web UI) is released as one image with its own
semver, independent of the SDK. API and UI share a single joint version.

Before tagging, make sure `CHANGELOG.md` has an entry covering the
release's Registry API / UI / Deployment changes (move them out of
`[Unreleased]`) — the GitHub release links to it.

### When to cut one

**After each significant change to the Registry API or the UI**, not in
batches. The image is the only route those changes have to a self-hosted
deployment: the hosted service builds from a commit, so it always runs the
newest API, but a self-hoster runs whatever the last `server-v*` tag built.
An unreleased API change therefore reaches nobody outside the hosted
deployment.

Letting releases lag has a specific failure mode, and it is silent. Version
skew degrades gracefully by design — an older registry answers nothing to an
endpoint it does not have, and the SDK falls back — so a self-hoster on a
stale image sees no error. They see a feature they upgraded the SDK for
quietly not working. `server-v0.1.2` sat for 18 days that way, through six
SDK releases (v0.19.0 → v0.22.0) — including the cross-build wake-up
endpoints v0.22.0's headline feature is built on.

"Significant" means anything a user could notice: new or changed endpoints, a
schema migration, a UI change, a dependency swap on the auth or security
path. A pure refactor with no external surface can wait for the next one.
Bump the minor when the HTTP surface grows or there is a migration, the patch
for fixes and dependency floors.

Bump `DEFAULT_SERVER_VERSION` in the same PR — the pin is what a fresh
`stardag self-host up` gets.

### SDK and server versions: upgraded together

There is no version gate in either direction on the v2 line. The SDK and
the registry server are one release line and are upgraded together: the
server does not read the client's version (the SDK sends a `User-Agent`
for logs only, `registry/_api_http.py`) and has no minimum-SDK setting,
and the SDK does not check the server's version before calling it.
`GET /api/v2/version` reports `server_version` and `api_version` for
humans and the UI, nothing more.

A mismatch fails on the first call to a route the other side does not
serve: a v2 SDK against a v1 registry gets a 404 on its first `/api/v2`
request (`NotFoundError`, detail `"Not Found"`, which
`stardag.exceptions.is_missing_route_error` tells apart from a
resource-level 404), and a v1 SDK against a v2 registry gets the same on
the removed `/api/v1` registry routes. The hosted service is upgraded
server-first and the SDK tagged after it; a self-hoster upgrades the server
and the SDK together. A change that breaks an existing SDK is therefore a
release-line decision, recorded in `CHANGELOG.md` and `RELEASE_NOTES.md`,
not a server setting. Crossing from v1, the v2 migration refuses to drop v1
builds and tasks unless `STARDAG_ACCEPT_V2_DATA_LOSS=1` is set for that
migration run (`stardag self-host upgrade --accept-data-loss` does so).

The image definition is `app/server.Dockerfile` (build context = repo root):

```bash
docker build -f app/server.Dockerfile -t stardag-server .
```

The image installs the API's dependencies from `app/stardag-api/uv.lock`,
hash-checked, through `app/stardag-api/install-locked.sh`. The API-only
`app/stardag-api/Dockerfile` and the `stardag self-host --from-source` image
use the same script. A dependency reaches a server image only through a lock
bump, and a lock that is out of date with `pyproject.toml` fails the build
rather than being re-resolved.

> **Python versions are decoupled for the prebuilt path.** `stardag
self-host up` deploys the prebuilt image by _reference_: it points the
> Modal `web`/`migrate` functions at module-level entry points in
> `lib/stardag/src/stardag/selfhost/_modal_entry.py` (`serialized=False`),
> which Modal imports inside the image. Nothing is cloudpickled, so the
> CLI's interpreter is independent of the Dockerfile's base Python — bump
> the Dockerfile freely. (Only `--from-source` still serializes function
> bodies with the client interpreter, and there the image's Python is
> matched to it automatically.)

To release, push a `server-vX.Y.Z` tag on `main`:

```bash
git tag server-vX.Y.Z
git push origin server-vX.Y.Z
```

CI (`.github/workflows/publish-server-image.yml`) then:

1. Builds the image and pushes it to
   `ghcr.io/stardag-dev/stardag-server:X.Y.Z` and `:latest`, with
   `STARDAG_SERVER_VERSION=X.Y.Z` baked in (surfaced at
   `GET /api/v2/version`).
2. Creates a GitHub Release for the tag with the web UI (extracted from the
   pushed image, so it is byte-identical to what the image serves) attached
   as `stardag-ui-dist-X.Y.Z.tar.gz` (for deployments that serve the UI
   separately, e.g. from S3/CDN).

### Pre-release

Both `publish.yml` (SDK) and `publish-server-image.yml` (server image) also
trigger on a release-candidate tag: `vX.Y.ZrcN` and `server-vX.Y.ZrcN`. Use
one to get a build in front of a consumer before the final cut — e.g. to
verify a v2-line pre-release end to end before committing to `X.Y.Z`:

```bash
# Server first, same order as a final release:
git tag server-vX.Y.ZrcN && git push origin server-vX.Y.ZrcN
git tag vX.Y.ZrcN && git push origin vX.Y.ZrcN
```

- **The server image publishes only `:X.Y.ZrcN`** — an rc never moves the
  mutable `:latest` tag, so `--server-version latest` (and
  `_latest_released_server_version`, the resolver behind it) never
  resolves to one. That is a separate question from what a plain
  `stardag self-host up`/`upgrade` deploys: those follow
  `DEFAULT_SERVER_VERSION` (or the recorded deployment), and an SDK
  release cut during this pre-release window intentionally points that
  constant at the matching `X.Y.ZrcN` — see the comment above it. To
  target the rc from a different SDK, pass it explicitly:
  `stardag self-host up --server-version X.Y.ZrcN`.
- **The SDK publishes to PyPI as a pre-release.** A plain `pip install
stardag` still resolves to the last final release; a consumer gets the
  rc only by pinning it exactly (`pip install stardag==X.Y.ZrcN`) or
  passing `--pre`.
- **Both GitHub Releases are marked pre-release**, so neither shows as the
  repo's "Latest release", and `_latest_released_server_version` (the
  `--server-version latest` resolver) skips them.
- `DEFAULT_SERVER_VERSION`
  (`lib/stardag/src/stardag/selfhost/_modal_app.py`) may point at an rc
  while a release line is still in flight — see the comment above the
  constant for when it moves to the final `X.Y.Z`.

### First release only: make the GHCR package public

The first push creates the `stardag-server` GHCR package with **private**
visibility. `stardag self-host` pulls the image anonymously
(`modal.Image.from_registry` without credentials), so the prebuilt-image
path fails for everyone until the package is made public. One-time step
after the first release workflow completes:

1. Go to the package settings:
   <https://github.com/orgs/stardag-dev/packages/container/stardag-server/settings>
2. Under "Danger Zone" → "Change package visibility", set it to **Public**.
3. While there, connect the package to the repository (adds the README and
   links it from the repo's Packages sidebar).

Verify with an anonymous pull: `docker logout ghcr.io && docker pull
ghcr.io/stardag-dev/stardag-server:X.Y.Z`.

`stardag self-host` deploys the prebuilt image by default; each SDK release
pins the server version it was tested against
(`DEFAULT_SERVER_VERSION` in `lib/stardag/src/stardag/selfhost/_modal_app.py`
— bump it when a new server version becomes the tested pairing).

### Version convention for non-release builds

Release builds get a clean `X.Y.Z` from the tag (CI passes it as the
`STARDAG_SERVER_VERSION` build arg). Any _other_ build of
`app/server.Dockerfile` (e.g. a deployment pipeline building from an
arbitrary commit) should derive the version with `scripts/server-version.sh`,
which normalizes `git describe --tags --match "server-v*"` to semver
build-metadata form — so deployments truthfully report their deviation from
the nearest release:

| State                          | Version          |
| ------------------------------ | ---------------- |
| Exactly at `server-vX.Y.Z`     | `X.Y.Z`          |
| N commits past the nearest tag | `X.Y.Z+N.g<sha>` |
| No `server-v*` tag reachable   | `0.0.0+g<sha>`   |

```bash
docker build -f app/server.Dockerfile \
  --build-arg STARDAG_SERVER_VERSION="$(scripts/server-version.sh)" .
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines on submitting changes.
