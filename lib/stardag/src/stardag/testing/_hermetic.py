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


@contextmanager
def hermetic_stardag_config(root: Path) -> typing.Generator[StardagConfig, None, None]:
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

    Modal's own config is left reachable: ``MODAL_CONFIG_PATH`` is pinned to
    the real ``~/.modal.toml`` (unless already set), so an explicitly enabled
    live Modal test -- and the subprocesses it starts -- still authenticate
    with the selected profile. Whether Modal is reached at all is decided by
    the live-test guard, not here.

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
    real_modal_config = Path("~/.modal.toml").expanduser()
    if "MODAL_CONFIG_PATH" not in os.environ and real_modal_config.exists():
        env_overrides["MODAL_CONFIG_PATH"] = str(real_modal_config)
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
