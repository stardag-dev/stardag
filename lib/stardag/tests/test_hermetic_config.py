"""Regression tests for hermetic test configuration.

The unit suite must never read the developer's ambient stardag configuration
(user/project ``config.toml``, active profile, or ``STARDAG_*`` env vars). A
machine-local *remote* default target root (e.g. an ``s3://`` / cloud-volume
root) used to leak into any test that built ``task.target()`` without its own
target-isolation fixture, failing it with a "URI ... does not match any of the
configured prefixes" error. The autouse ``hermetic_config`` fixture in
``conftest.py`` guarantees a local, offline baseline instead.
"""

import os
import types
import uuid
from pathlib import Path

import httpx
import pytest

import stardag as sd
from stardag import LocalFileTarget
from stardag.config import (
    StardagConfig,
    TargetConfig,
    clear_config_cache,
    config_provider,
    load_config,
)
from stardag.registry import NoOpRegistry, registry_provider
from stardag.target.serialize import FileSerializable
from stardag.testing import InMemoryRegistry, hermetic_stardag_config


class _HermeticIntTask(sd.Task[int]):
    value: int = 0

    def run(self):
        self._save(self.value)


def test_baseline_is_the_hermetic_helper(hermetic_config: StardagConfig):
    """What only the helper makes true -- so this fails if the isolation is
    removed, even on a machine with no stardag config at all (CI), and
    whatever earlier tests cached."""
    assert config_provider.get() is hermetic_config
    assert config_provider.get().registry is None
    target_root = Path(hermetic_config.target.roots["default"])
    assert Path.home() == target_root.parent / "home"
    assert not (Path.home() / ".stardag").exists()
    assert isinstance(registry_provider.get(), NoOpRegistry)


def test_config_is_offline_by_default():
    """No ambient registry leaks into the suite."""
    assert config_provider.get().registry is None


def test_home_is_an_empty_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, http_requests: list[str]
):
    """``~/.stardag`` -- the user config, credentials and caches -- resolves to
    an empty temp directory, so a test that clears the config cache and
    reloads cannot read the developer's user config.

    Run from a temp directory: a *project* config in an ancestor of the
    checkout is legitimately found by a reload, and is not what this checks.
    """
    monkeypatch.chdir(tmp_path)
    assert not (Path.home() / ".stardag").exists()
    clear_config_cache()
    assert load_config().registry is None
    assert http_requests == []


def test_reloaded_default_target_root_is_under_the_isolated_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, http_requests: list[str]
):
    """A reload falls back to the default target root under the *current*
    home, not the one resolved when stardag was imported."""
    monkeypatch.chdir(tmp_path)
    clear_config_cache()
    root = load_config().target.roots["default"]
    assert Path(root).is_relative_to(Path.home())
    assert TargetConfig().roots["default"] == root
    assert http_requests == []


def test_default_target_root_is_local():
    """The default target root is a local filesystem path, not a remote scheme
    inherited from the developer's config."""
    default_root = config_provider.get().target.roots["default"]
    assert "://" not in default_root


def test_target_builds_local_regardless_of_ambient_config():
    """Building a task target succeeds and yields a local file target — the
    exact path that broke when ambient config supplied a remote root."""
    target = _HermeticIntTask(value=1).target()
    assert isinstance(target, FileSerializable)
    assert isinstance(target.wrapped, LocalFileTarget)


# --- The developer-machine guard --------------------------------------------
#
# A developer's real ``~/.stardag/config.toml`` usually names a registry in its
# default profile. These tests stand one up -- pointing at an unroutable
# address -- make every HTTP request fail loudly, and check that neither the
# suite's baseline nor a test that reloads config with ``HOME`` overridden
# reaches it.

_UNROUTABLE_REGISTRY = "http://127.0.0.1:9"


def _write_developer_config(real_home: Path) -> None:
    config = real_home / ".stardag" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f"""
[registry.someregistry]
url = "{_UNROUTABLE_REGISTRY}"

[profile.default-profile]
registry = "someregistry"
workspace = "{uuid.uuid4()}"
environment = "{uuid.uuid4()}"

[default]
profile = "default-profile"
"""
    )


@pytest.fixture
def http_requests(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every HTTP request made through httpx fails the test, and is recorded
    in case something swallows the error."""
    requests: list[str] = []

    def _refuse(self, request: httpx.Request):
        requests.append(str(request.url))
        raise AssertionError(f"unexpected HTTP request: {request.url}")

    async def _refuse_aio(self, request: httpx.Request):
        return _refuse(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _refuse_aio)
    return requests


@pytest.fixture
def developer_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> types.SimpleNamespace:
    """A "real" home holding a developer config, recorded as the account's
    home directory (what ``pwd`` reports, whatever ``HOME`` says), and a
    working directory inside a project below it."""
    pwd = pytest.importorskip("pwd")

    real_home = tmp_path / "real-home"
    _write_developer_config(real_home)
    real_entry = pwd.getpwuid(os.getuid())
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda uid: types.SimpleNamespace(
            pw_dir=str(real_home), pw_name=real_entry.pw_name
        ),
    )
    cwd = real_home / "code" / "some-project" / "src"
    cwd.mkdir(parents=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(Path, "home", lambda: real_home)
    monkeypatch.setenv("HOME", str(real_home))
    return types.SimpleNamespace(real_home=real_home)


def _build_one() -> None:
    sd.build(_HermeticIntTask(value=7))


def test_baseline_build_makes_no_request(
    developer_machine, http_requests, hermetic_config: StardagConfig
):
    """Under the suite's baseline, a build with the default registry stays
    offline -- the developer's profile is never resolved."""
    assert config_provider.get() is hermetic_config
    _build_one()
    assert http_requests == []
    assert isinstance(registry_provider.get(), NoOpRegistry)


def test_real_home_is_the_user_config_without_a_home_override(developer_machine):
    """The control for the test below: with ``HOME`` left alone, a reload does
    read the developer's config -- as the *user* config. That is why the
    suite's baseline points ``Path.home()`` at an empty directory."""
    clear_config_cache()
    assert load_config().registry is not None


def test_home_override_does_not_turn_the_real_home_into_a_project_config(
    developer_machine,
    http_requests,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """With ``HOME`` pointed elsewhere for isolation, a reload does not pick
    the developer's config up as a *project* config either, by walking up from
    a working directory below the real home -- so a build stays offline."""
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("HOME", str(fake_home))

    clear_config_cache()
    registry_provider.clear()
    assert load_config().registry is None
    _build_one()
    assert http_requests == []
    assert isinstance(registry_provider.get(), NoOpRegistry)


def test_guard_bites(developer_machine, http_requests):
    """The tripwire is real: with the developer's config loaded, a build does
    attempt a request to the profile's registry."""
    clear_config_cache()
    registry_provider.clear()
    with pytest.raises(BaseException):
        _build_one()
    assert http_requests, "the developer config should have produced a request"
    assert all(url.startswith(_UNROUTABLE_REGISTRY) for url in http_requests)


# --- The helper itself -------------------------------------------------------


def test_helper_restores_an_enclosing_registry_override(tmp_path: Path):
    """Nested inside an outer registry override, the helper is offline inside
    and hands the outer registry back on exit."""
    outer = InMemoryRegistry()
    with registry_provider.override(outer):
        with hermetic_stardag_config(tmp_path):
            assert isinstance(registry_provider.get(), NoOpRegistry)
        assert registry_provider.get() is outer


@pytest.mark.parametrize(
    "live_tier_var",
    [
        ("STARDAG_MODAL_LIVE_TESTS", "1"),
        ("STARDAG_MODAL_TEST_PROFILE", "some-profile"),
        ("STARDAG_MODAL_TEST_WORKSPACE", "some-workspace"),
    ],
)
def test_helper_keeps_the_modal_config_reachable_for_the_live_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_tier_var
):
    """``HOME`` moves, but a run that asks for the live Modal tier (and the
    subprocesses its tests start) still finds the selected Modal profile."""
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    (real_home / ".modal.toml").write_text("")
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("MODAL_CONFIG_PATH", raising=False)
    monkeypatch.setenv(*live_tier_var)

    with hermetic_stardag_config(tmp_path / "hermetic"):
        assert Path.home() != real_home
        assert os.environ["MODAL_CONFIG_PATH"] == str(real_home / ".modal.toml")
    assert "MODAL_CONFIG_PATH" not in os.environ


@pytest.mark.parametrize("live_tests", [None, "0", "auto"])
def test_helper_hides_the_modal_config_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_tests
):
    """Without a request for the live tier, Modal finds no profile at all."""
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    (real_home / ".modal.toml").write_text("")
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(real_home / ".modal.toml"))
    for var in ("STARDAG_MODAL_TEST_PROFILE", "STARDAG_MODAL_TEST_WORKSPACE"):
        monkeypatch.delenv(var, raising=False)
    if live_tests is None:
        monkeypatch.delenv("STARDAG_MODAL_LIVE_TESTS", raising=False)
    else:
        monkeypatch.setenv("STARDAG_MODAL_LIVE_TESTS", live_tests)

    with hermetic_stardag_config(tmp_path / "hermetic"):
        hidden = Path(os.environ["MODAL_CONFIG_PATH"])
        assert not hidden.exists()
        assert hidden.is_relative_to(tmp_path / "hermetic")
    assert os.environ["MODAL_CONFIG_PATH"] == str(real_home / ".modal.toml")


def test_no_http_requests_trips_on_httpx_and_aiohttp():
    from stardag.testing import no_http_requests

    with no_http_requests():
        with pytest.raises(AssertionError, match="unexpected HTTP request"):
            httpx.get("http://127.0.0.1:9/")
        aiohttp = pytest.importorskip("aiohttp")

        async def _get():
            async with aiohttp.ClientSession() as session:
                await session.get("http://127.0.0.1:9/")

        import asyncio

        with pytest.raises(AssertionError, match="unexpected HTTP request"):
            asyncio.run(_get())


def test_modal_config_follows_the_session_live_tier_request():
    """Run by the test below in a subprocess; a no-op in a normal run."""
    expected = os.environ.get("_HERMETIC_TEST_EXPECT_MODAL_CONFIG")
    if expected is None:
        pytest.skip("only meaningful when launched by the test below")
    assert os.environ.get("MODAL_CONFIG_PATH") == expected


@pytest.mark.parametrize("live", [True, False])
def test_fixture_chain_honours_a_live_tier_request(tmp_path: Path, live: bool):
    """The autouse fixtures clear ``STARDAG_*`` before the hermetic config is
    built, so the live-tier request must be captured earlier, at conftest
    import. Checked end to end, in a fresh pytest process started with (or
    without) ``STARDAG_MODAL_LIVE_TESTS=1``."""
    import subprocess
    import sys

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    modal_config = fake_home / ".modal.toml"
    modal_config.write_text("")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("STARDAG_") and k != "MODAL_CONFIG_PATH"
    }
    env.update(HOME=str(fake_home), STARDAG_NO_REGISTRY="1")
    if live:
        env.update(
            STARDAG_MODAL_LIVE_TESTS="1",
            _HERMETIC_TEST_EXPECT_MODAL_CONFIG=str(modal_config),
        )
    else:
        env.update(STARDAG_MODAL_LIVE_TESTS="0", _HERMETIC_TEST_EXPECT_HIDDEN="1")
    node = f"{__file__}::test_modal_config_follows_the_session_live_tier_request"
    if not live:
        # Hidden: a nonexistent path under the hermetic root, so only assert
        # it is not the real one.
        node = f"{__file__}::test_modal_config_is_hidden_without_a_live_tier"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", node],
        cwd=Path(__file__).parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout, result.stdout


def test_modal_config_is_hidden_without_a_live_tier():
    """Run by the test above in a subprocess; a no-op in a normal run."""
    if not os.environ.get("_HERMETIC_TEST_EXPECT_HIDDEN"):
        pytest.skip("only meaningful when launched by the test above")
    assert not Path(os.environ["MODAL_CONFIG_PATH"]).exists()
