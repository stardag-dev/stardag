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


def test_config_is_offline_by_default():
    """No ambient registry leaks into the suite."""
    assert config_provider.get().registry is None


def test_home_is_an_empty_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


def test_reloaded_default_target_root_is_under_the_isolated_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A reload falls back to the default target root under the *current*
    home, not the one resolved when stardag was imported."""
    monkeypatch.chdir(tmp_path)
    clear_config_cache()
    root = load_config().target.roots["default"]
    assert Path(root).is_relative_to(Path.home())
    assert TargetConfig().roots["default"] == root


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


def test_baseline_build_makes_no_request(developer_machine, http_requests):
    """Under the suite's baseline, a build with the default registry stays
    offline -- the developer's profile is never resolved."""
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


def test_helper_keeps_the_modal_config_reachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``HOME`` moves, but an explicitly enabled live Modal test (and its
    subprocesses) still find the selected Modal profile."""
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    (real_home / ".modal.toml").write_text("")
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("MODAL_CONFIG_PATH", raising=False)

    with hermetic_stardag_config(tmp_path / "hermetic"):
        assert Path.home() != real_home
        assert os.environ["MODAL_CONFIG_PATH"] == str(real_home / ".modal.toml")
    assert "MODAL_CONFIG_PATH" not in os.environ
