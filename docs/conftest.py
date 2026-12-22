"""Fixtures for markdown-docs tests of docstrings (hence must be outside of
src/stardag)."""

import os
import typing
from pathlib import Path

import pytest
from stardag.target import (
    InMemoryFileTarget,
    LocalFileTarget,
    target_factory_provider,
)
from stardag.target._factory import TargetFactory
from stardag.utils.testing.env import temp_env_vars


def pytest_markdown_docs_globals():
    import stardag as sd

    return {"sd": sd}


@pytest.fixture(scope="session")
def default_in_memory_fs_target_prefix():
    return "in-memory://"


@pytest.fixture(scope="function")
def default_local_target_tmp_path(
    tmp_path: Path,
    hermetic_config: None,
    default_in_memory_fs_target_prefix: str,
) -> typing.Generator[Path, None, None]:
    import json

    default_root = tmp_path.absolute() / "default-root"
    default_root.mkdir(parents=True, exist_ok=False)

    # Set env var so subprocesses (multiprocessing) can pick it up
    target_roots = {"default": str(default_root)}
    with temp_env_vars({"STARDAG_TARGET_ROOTS": json.dumps(target_roots)}):
        with target_factory_provider.override(
            TargetFactory(
                target_roots=target_roots,
                prefix_to_target_prototype={
                    "/": LocalFileTarget,
                    default_in_memory_fs_target_prefix: InMemoryFileTarget,
                },
            )
        ):
            yield default_root


@pytest.fixture(scope="function")
def _default_in_memory_fs_target_factory(
    default_in_memory_fs_target_prefix,
    hermetic_config: None,
) -> typing.Generator[TargetFactory, None, None]:
    with target_factory_provider.override(
        TargetFactory(
            target_roots={"default": default_in_memory_fs_target_prefix},
            prefix_to_target_prototype={
                "/": LocalFileTarget,
                default_in_memory_fs_target_prefix: InMemoryFileTarget,
            },
        )
    ) as target_factory:
        with InMemoryFileTarget.cleared():
            yield target_factory


# This is autoused (default for all tests) to ensure that file system targets don't
# write to disk unless explicitly overridden in a test.
@pytest.fixture(scope="function", autouse=True)
def default_in_memory_fs_target(
    _default_in_memory_fs_target_factory,
) -> typing.Type[InMemoryFileTarget]:
    return InMemoryFileTarget


@pytest.fixture(scope="function", autouse=True)
def cleared_stardag_env_vars() -> typing.Generator[None, None, None]:
    """Clear STARDAG_* environment variables for the duration of the test."""
    stardag_env_vars = [var for var in os.environ if var.startswith("STARDAG_")]
    with temp_env_vars({var: None for var in stardag_env_vars}):
        yield


@pytest.fixture(scope="function", autouse=True)
def hermetic_config(
    cleared_stardag_env_vars: None,
    tmp_path_factory: pytest.TempPathFactory,
) -> typing.Generator[None, None, None]:
    """Run every docs example offline, isolated from the developer's stardag config.

    Clearing ``STARDAG_*`` is not enough: with no env vars set, config falls
    back to the user config (``~/.stardag/config.toml``) and its default
    profile, so a build would talk to whatever registry that profile names.
    See ``stardag.testing.hermetic_stardag_config``. ``STARDAG_NO_REGISTRY``
    is set on top, so a subprocess the test starts is offline too.
    """
    from stardag.testing import hermetic_stardag_config

    with hermetic_stardag_config(tmp_path_factory.mktemp("hermetic-config")):
        with temp_env_vars({"STARDAG_NO_REGISTRY": "1"}):
            yield


@pytest.fixture(scope="function", autouse=True)
def no_http_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any example that makes an HTTP request.

    The guard behind ``hermetic_config``: no example needs the network, so a
    request can only mean configuration leaked in from somewhere -- most
    likely a registry named by the developer's default profile.
    """
    import httpx

    def _refuse(self, request: httpx.Request):
        raise AssertionError(f"unexpected HTTP request in a docs test: {request.url}")

    async def _refuse_aio(self, request: httpx.Request):
        _refuse(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _refuse_aio)
