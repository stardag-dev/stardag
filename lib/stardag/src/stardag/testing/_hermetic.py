"""Isolate a test process from the developer's ambient stardag configuration.

Configuration is resolved from ``STARDAG_*`` environment variables, the user
config (``~/.stardag/config.toml``) and its active profile, and a project
config (``.stardag/config.toml`` in the working directory or a parent). On a
developer machine those name a real registry, so a test that builds with the
configured registry would otherwise talk to whatever the developer's default
profile points at.
"""

from __future__ import annotations

import os
import typing
from contextlib import contextmanager
from pathlib import Path

from stardag.config import (
    DEFAULT_TARGET_ROOT_KEY,
    StardagConfig,
    TargetConfig,
    config_provider,
)
from stardag.registry import RegistryABC, registry_provider
from stardag.target import target_factory_provider
from stardag.target._factory import TargetFactory
from stardag.utils.env import temp_env_vars
from stardag.utils.resource_provider import _ResourceUnset


_LIVE_TIER_REQUIRED = ("1", "true", "require")


def live_modal_tier_requested() -> bool:
    """Whether the current environment asks for the live Modal tier.

    Read it before anything clears ``STARDAG_*`` -- e.g. at conftest import --
    and pass it to :func:`hermetic_stardag_config`.
    """
    mode = os.environ.get("STARDAG_MODAL_LIVE_TESTS", "").strip().lower()
    return mode in _LIVE_TIER_REQUIRED or bool(
        os.environ.get("STARDAG_MODAL_TEST_PROFILE")
        or os.environ.get("STARDAG_MODAL_TEST_WORKSPACE")
    )


@contextmanager
def no_http_requests() -> typing.Generator[None, None, None]:
    """Make every HTTP request through httpx (and aiohttp, if installed) raise.

    A tripwire for code that is meant to stay offline: a request can then
    only mean configuration leaked in from somewhere.
    """
    import httpx

    def _refuse(url: object) -> typing.NoReturn:
        raise AssertionError(f"unexpected HTTP request: {url}")

    def _httpx(self, request: httpx.Request):
        _refuse(request.url)

    async def _httpx_aio(self, request: httpx.Request):
        _refuse(request.url)

    patches: list[tuple[object, str, object]] = [
        (httpx.HTTPTransport, "handle_request", _httpx),
        (httpx.AsyncHTTPTransport, "handle_async_request", _httpx_aio),
    ]
    try:
        import aiohttp  # pyright: ignore[reportMissingImports]
    except ImportError:
        pass
    else:

        async def _aiohttp(self, method, str_or_url, *args, **kwargs):
            _refuse(str_or_url)

        patches.append((aiohttp.ClientSession, "_request", _aiohttp))

    originals = [(owner, name, owner.__dict__[name]) for owner, name, _ in patches]  # type: ignore[attr-defined]
    try:
        for owner, name, replacement in patches:
            setattr(owner, name, replacement)
        yield
    finally:
        for owner, name, original in originals:
            setattr(owner, name, original)


@contextmanager
def hermetic_stardag_config(
    root: Path, *, live_modal_tier: bool | None = None
) -> typing.Generator[StardagConfig, None, None]:
    """Run the enclosed code offline, isolated from ambient stardag config.

    Within the context, in this process:

    - every ``STARDAG_*`` environment variable is unset;
    - ``HOME`` (and ``USERPROFILE``, which Windows reads instead) is an empty
      directory under ``root``, so ``Path.home()`` and ``~`` resolve there and
      the user config, credentials and caches under ``~/.stardag`` are not
      read -- here or in a subprocess;
    - ``config_provider`` is an offline config (no registry) with a local
      default target root under ``root``, and ``target_factory_provider`` is
      rebuilt from it;
    - ``registry_provider`` is reset, so it re-initializes from that config
      (a :class:`~stardag.registry.NoOpRegistry`) rather than keeping a
      registry resolved from ambient config earlier in the process. On exit
      the registry in effect before is restored, so the helper nests inside
      an outer registry override.

    Modal's config file is hidden too: ``MODAL_CONFIG_PATH`` points at a
    nonexistent file, so neither this process (if it has not imported
    ``modal`` yet) nor a subprocess finds a Modal profile. The exception is a
    run that asks for the live Modal tier (``STARDAG_MODAL_LIVE_TESTS=1``, or
    ``STARDAG_MODAL_TEST_PROFILE`` / ``STARDAG_MODAL_TEST_WORKSPACE`` set):
    there it is pinned to the real ``~/.modal.toml`` (unless already set), so
    live tests and the subprocesses they start still authenticate with the
    selected profile.

    A test can still override any of these on top, and a test that clears the
    config cache and reloads gets the isolated home rather than the real one.
    ``find_project_config`` additionally never takes a ``.stardag`` directory
    in a home directory -- the real one included -- for a project config.

    A reload still reads a genuine project config (``.stardag/config.toml``
    in the working directory or an ancestor that is not a home directory);
    the baseline itself never loads config files. A test that reloads should
    ``chdir`` to a temp directory, or call ``load_config(use_project_config=
    False)``.

    Subprocesses inherit the environment (cleared ``STARDAG_*``, the isolated
    home) but none of the in-process providers: run them with
    ``STARDAG_NO_REGISTRY=1`` for an offline guarantee that does not depend on
    the working directory.

    Args:
        root: An empty, writable directory owned by the caller (e.g. a pytest
            ``tmp_path``) to hold the isolated home and target root.
        live_modal_tier: Whether the run asks for the live Modal tier. By
            default it is read from the environment on entry, which is too
            late if something has already cleared ``STARDAG_*``: capture it
            with :func:`live_modal_tier_requested` first in that case.

    Yields:
        The hermetic config in effect.
    """
    root = Path(root).absolute()  # a relative HOME would move with the cwd
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    target_root = root / "target-root"
    target_root.mkdir(parents=True, exist_ok=True)
    config = StardagConfig(
        registry=None,
        target=TargetConfig(roots={DEFAULT_TARGET_ROOT_KEY: str(target_root)}),
    )
    stardag_env_vars = [var for var in os.environ if var.startswith("STARDAG_")]
    env_overrides: dict[str, str | None] = {var: None for var in stardag_env_vars}
    if live_modal_tier is None:
        live_modal_tier = live_modal_tier_requested()
    if live_modal_tier:
        real_modal_config = Path("~/.modal.toml").expanduser()
        if "MODAL_CONFIG_PATH" not in os.environ and real_modal_config.exists():
            env_overrides["MODAL_CONFIG_PATH"] = str(real_modal_config)
    else:
        # Deliberately nonexistent: Modal then runs without a profile.
        env_overrides["MODAL_CONFIG_PATH"] = str(root / "no-modal-config.toml")
    env_overrides["HOME"] = str(home)
    if os.name == "nt" or "USERPROFILE" in os.environ:
        env_overrides["USERPROFILE"] = str(home)
    with temp_env_vars(env_overrides):
        with config_provider.override(config):
            # A scoped reset: unset inside, so it lazily re-initializes from
            # the hermetic config, and whatever was in effect before restored
            # on exit.
            unset = typing.cast(RegistryABC, _ResourceUnset)
            with registry_provider.override(unset):
                # Build the factory inside the config override so it reads the
                # hermetic roots, not a factory built from ambient config
                # earlier.
                with target_factory_provider.override(TargetFactory()):
                    yield config
