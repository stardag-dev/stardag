"""Tests for stardag.config module."""

from pathlib import Path

import pytest

from pydantic import SecretStr

from stardag.config import (
    DEFAULT_API_TIMEOUT,
    DEFAULT_TARGET_ROOT_KEY,
    ConfigContext,
    RegistryAuth,
    RegistryConfig,
    StardagConfig,
    clear_config_cache,
    get_config,
    load_config,
)
from stardag.config.models import ProfileConfig, TomlConfig
from stardag.config.paths import find_project_config, get_default_target_root


@pytest.fixture
def temp_stardag_dir(tmp_path, monkeypatch):
    """Create a temporary stardag directory and patch Path.home()."""
    stardag_dir = tmp_path / ".stardag"
    stardag_dir.mkdir()

    # Patch Path.home() to return tmp_path
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # Clear the config cache
    clear_config_cache()

    return stardag_dir


@pytest.fixture
def temp_project_dir(tmp_path, monkeypatch):
    """Create a temporary project directory with .stardag/config.toml."""
    project_dir = tmp_path / "my-project"
    project_dir.mkdir()
    stardag_config_dir = project_dir / ".stardag"
    stardag_config_dir.mkdir()

    # Change working directory to the project
    monkeypatch.chdir(project_dir)

    return project_dir


def write_toml(path: Path, content: str) -> None:
    """Write a TOML file, handling tomli-w dependency."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


class TestTomlConfig:
    def test_parses_empty_dict(self):
        """Test parsing empty config."""
        config = TomlConfig.from_toml_dict({})
        assert config.registry == {}
        assert config.profile == {}
        assert config.default == {}

    def test_parses_registries(self):
        """Test parsing registry configuration."""
        config = TomlConfig.from_toml_dict(
            {
                "registry": {
                    "local": {"url": "http://localhost:8000"},
                    "central": {"url": "https://api.stardag.com"},
                }
            }
        )
        assert "local" in config.registry
        assert config.registry["local"] == "http://localhost:8000"
        assert config.registry["central"] == "https://api.stardag.com"

    def test_parses_profiles(self):
        """Test parsing profile configuration."""
        config = TomlConfig.from_toml_dict(
            {
                "profile": {
                    "dev": {
                        "registry": "local",
                        "workspace": "my-workspace",
                        "environment": "dev-env",
                    }
                }
            }
        )
        assert "dev" in config.profile
        assert config.profile["dev"].registry == "local"
        assert config.profile["dev"].workspace == "my-workspace"
        assert config.profile["dev"].environment == "dev-env"

    def test_parses_default(self):
        """Test parsing default profile setting."""
        config = TomlConfig.from_toml_dict({"default": {"profile": "dev"}})
        assert config.default.get("profile") == "dev"


class TestFindProjectConfig:
    def test_finds_config_in_current_dir(self, temp_project_dir):
        config_path = temp_project_dir / ".stardag" / "config.toml"
        write_toml(config_path, "[default]\nprofile = 'local'\n")

        found = find_project_config()
        assert found == config_path

    def test_finds_config_in_parent_dir(self, temp_project_dir, monkeypatch):
        config_path = temp_project_dir / ".stardag" / "config.toml"
        write_toml(config_path, "[default]\nprofile = 'local'\n")

        # Create and change to subdirectory
        subdir = temp_project_dir / "src" / "module"
        subdir.mkdir(parents=True)
        monkeypatch.chdir(subdir)

        found = find_project_config()
        assert found == config_path

    def test_returns_none_when_not_found(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert find_project_config() is None

    @pytest.fixture
    def account_home(self, tmp_path, monkeypatch):
        """The account's home directory as ``pwd`` reports it -- the real
        home, whatever ``HOME`` says -- holding a user config."""
        pwd = pytest.importorskip("pwd")
        home = tmp_path / "account-home"
        write_toml(home / ".stardag" / "config.toml", "[default]\nprofile = 'x'\n")
        monkeypatch.setattr(
            pwd, "getpwuid", lambda uid: type("E", (), {"pw_dir": str(home)})()
        )
        return home

    def test_skips_the_real_home_config_when_home_is_overridden(
        self, tmp_path, monkeypatch, account_home
    ):
        """With ``HOME`` pointed elsewhere, the real home's ``.stardag`` no
        longer equals the user config path, but it is still not a project."""
        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)
        workdir = account_home / "code" / "project"
        workdir.mkdir(parents=True)
        monkeypatch.chdir(workdir)

        assert find_project_config() is None

    def test_skips_the_user_config_below_home(self, monkeypatch, account_home):
        monkeypatch.setattr(Path, "home", lambda: account_home)
        workdir = account_home / "code" / "project"
        workdir.mkdir(parents=True)
        monkeypatch.chdir(workdir)

        assert find_project_config() is None

    def test_finds_a_project_below_the_real_home_when_home_is_overridden(
        self, tmp_path, monkeypatch, account_home
    ):
        """A real project config is still found, and wins over the skipped
        home config further up."""
        fake_home = tmp_path / "fake-home"
        fake_home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: fake_home)
        project = account_home / "code" / "project"
        config_path = project / ".stardag" / "config.toml"
        write_toml(config_path, "[default]\nprofile = 'local'\n")
        workdir = project / "src"
        workdir.mkdir(parents=True)
        monkeypatch.chdir(workdir)

        assert find_project_config() == config_path


class TestLoadConfig:
    def test_returns_defaults_when_no_config_files(self, temp_stardag_dir, monkeypatch):
        # Ensure no project config
        monkeypatch.chdir(temp_stardag_dir.parent)

        config = load_config(use_project_config=False)

        assert config.target.roots == {
            DEFAULT_TARGET_ROOT_KEY: get_default_target_root()
        }
        assert config.registry is None

    def test_loads_from_user_config_toml(self, temp_stardag_dir, monkeypatch):
        monkeypatch.chdir(temp_stardag_dir.parent)

        # Create user config.toml
        config_path = temp_stardag_dir / "config.toml"
        write_toml(
            config_path,
            """
[registry.local]
url = "http://my-api:9000"

[profile.dev]
registry = "local"
workspace = "workspace-123"
environment = "env-456"

[default]
profile = "dev"
""",
        )

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert isinstance(config, StardagConfig)
        assert config.context.profile == "dev"
        assert config.context.registry_name == "local"
        assert config.registry is not None
        assert config.registry.url == "http://my-api:9000"
        assert config.registry.workspace_id == "workspace-123"
        assert config.registry.environment_id == "env-456"

    def test_env_vars_override_config(self, temp_stardag_dir, monkeypatch):
        monkeypatch.chdir(temp_stardag_dir.parent)

        # Create user config
        config_path = temp_stardag_dir / "config.toml"
        write_toml(
            config_path,
            """
[registry.local]
url = "http://registry-api:9000"

[profile.dev]
registry = "local"
workspace = "config-workspace"
environment = "config-env"

[default]
profile = "dev"
""",
        )

        # Set env vars (should override)
        monkeypatch.setenv("STARDAG_API_URL", "http://env-api:8080")
        monkeypatch.setenv("STARDAG_WORKSPACE_ID", "env-workspace")
        monkeypatch.setenv("STARDAG_ENVIRONMENT_ID", "env-env")

        clear_config_cache()
        config = load_config(use_project_config=False)

        # Direct env vars override profile-based config
        assert config.registry is not None
        assert config.registry.url == "http://env-api:8080"
        assert config.registry.workspace_id == "env-workspace"
        assert config.registry.environment_id == "env-env"

    def test_profile_env_var_selects_profile(self, temp_stardag_dir, monkeypatch):
        monkeypatch.chdir(temp_stardag_dir.parent)

        # Create config with multiple profiles
        config_path = temp_stardag_dir / "config.toml"
        write_toml(
            config_path,
            """
[registry.local]
url = "http://localhost:8000"

[registry.prod]
url = "https://api.stardag.com"

[profile.dev]
registry = "local"
workspace = "dev-workspace"
environment = "dev-env"

[profile.prod]
registry = "prod"
workspace = "prod-workspace"
environment = "prod-env"

[default]
profile = "dev"
""",
        )

        # Select prod profile via env var
        monkeypatch.setenv("STARDAG_PROFILE", "prod")

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert isinstance(config, StardagConfig)
        assert config.context.profile == "prod"
        assert config.context.registry_name == "prod"
        assert config.registry is not None
        assert config.registry.url == "https://api.stardag.com"
        assert config.registry.workspace_id == "prod-workspace"
        assert config.registry.environment_id == "prod-env"

    def test_project_config_overrides_user_config(
        self, temp_stardag_dir, temp_project_dir, monkeypatch
    ):
        # Create user config
        user_config = temp_stardag_dir / "config.toml"
        write_toml(
            user_config,
            """
[registry.local]
url = "http://localhost:8000"

[profile.dev]
registry = "local"
workspace = "user-workspace"
environment = "user-env"

[default]
profile = "dev"
""",
        )

        # Create project config (overrides)
        project_config = temp_project_dir / ".stardag" / "config.toml"
        write_toml(
            project_config,
            """
[profile.dev]
registry = "local"
workspace = "project-workspace"
environment = "project-env"
""",
        )

        clear_config_cache()
        config = load_config()

        # Project config should override user config
        assert config.registry is not None
        assert config.registry.workspace_id == "project-workspace"
        assert config.registry.environment_id == "project-env"

    def test_api_key_from_env_var(self, temp_stardag_dir, monkeypatch):
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_API_KEY", "my-api-key")

        clear_config_cache()
        config = load_config(use_project_config=False)

        # Without a registry URL, api_key alone doesn't create a RegistryConfig
        assert config.registry is None

    def test_api_key_with_registry_url(self, temp_stardag_dir, monkeypatch):
        """API key + registry URL creates a RegistryConfig with auth."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_API_KEY", "my-api-key")
        monkeypatch.setenv("STARDAG_API_URL", "http://localhost:8000")

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.registry is not None
        assert config.registry.auth.api_key is not None
        assert config.registry.auth.api_key.get_secret_value() == "my-api-key"

    def test_env_var_overrides_inherit_user_from_profile(
        self, temp_stardag_dir, monkeypatch
    ):
        """Direct env var overrides still pick up user from active profile."""
        monkeypatch.chdir(temp_stardag_dir.parent)

        config_path = temp_stardag_dir / "config.toml"
        write_toml(
            config_path,
            """
[registry.cloud]
url = "https://old-url.example.com"

[profile.myprofile]
registry = "cloud"
user = "me@example.com"
workspace = "profile-ws"
environment = "profile-env"

[default]
profile = "myprofile"
""",
        )

        # Env vars override URL/workspace/environment
        monkeypatch.setenv("STARDAG_API_URL", "https://api.stardag.com")
        monkeypatch.setenv("STARDAG_WORKSPACE_ID", "override-ws")
        monkeypatch.setenv("STARDAG_ENVIRONMENT_ID", "override-env")

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.registry is not None
        # URL/workspace/env come from env vars
        assert config.registry.url == "https://api.stardag.com"
        assert config.registry.workspace_id == "override-ws"
        assert config.registry.environment_id == "override-env"
        # User inherited from profile (needed for token auth)
        assert config.registry.auth.user_email == "me@example.com"
        # Context shows profile was used
        assert config.context.profile == "myprofile"
        assert config.context.registry_name == "cloud"

    def test_deprecated_registry_url_env_var(self, temp_stardag_dir, monkeypatch):
        """STARDAG_REGISTRY_URL still works as deprecated alias."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_REGISTRY_URL", "http://legacy-url:8000")

        clear_config_cache()
        import warnings

        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            config = load_config(use_project_config=False)

        assert config.registry is not None
        assert config.registry.url == "http://legacy-url:8000"
        # Should have emitted a deprecation warning
        assert any("STARDAG_REGISTRY_URL is deprecated" in str(x.message) for x in w)

    def test_api_url_takes_precedence_over_registry_url(
        self, temp_stardag_dir, monkeypatch
    ):
        """STARDAG_API_URL takes precedence over deprecated STARDAG_REGISTRY_URL."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_API_URL", "http://canonical:8000")
        monkeypatch.setenv("STARDAG_REGISTRY_URL", "http://legacy:9000")

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.registry is not None
        assert config.registry.url == "http://canonical:8000"

    def test_target_roots_from_json_env_var(self, temp_stardag_dir, monkeypatch):
        """STARDAG_TARGET_ROOTS as a JSON string sets target roots."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv(
            "STARDAG_TARGET_ROOTS",
            '{"default": "/tmp/root", "s3": "s3://bucket/prefix"}',
        )

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.target.roots == {
            "default": "/tmp/root",
            "s3": "s3://bucket/prefix",
        }

    def test_target_roots_from_double_underscore_env_vars(
        self, temp_stardag_dir, monkeypatch
    ):
        """STARDAG_TARGET_ROOTS__<KEY>=<uri> env vars set individual target roots."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_TARGET_ROOTS__DEFAULT", "/tmp/root")
        monkeypatch.setenv("STARDAG_TARGET_ROOTS__S3", "s3://bucket/prefix")

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.target.roots == {
            "default": "/tmp/root",
            "s3": "s3://bucket/prefix",
        }

    def test_target_roots_json_overrides_double_underscore(
        self, temp_stardag_dir, monkeypatch
    ):
        """STARDAG_TARGET_ROOTS (JSON) takes precedence over __KEY env vars."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_TARGET_ROOTS", '{"json-root": "/from/json"}')
        monkeypatch.setenv("STARDAG_TARGET_ROOTS__IGNORED", "/should/be/ignored")

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.target.roots == {"json-root": "/from/json"}


class TestNoRegistry:
    def test_no_registry_env_var(self, temp_stardag_dir, monkeypatch):
        """STARDAG_NO_REGISTRY=1 forces offline/local mode."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_NO_REGISTRY", "1")

        # Even with a profile configured, registry should be None
        config_path = temp_stardag_dir / "config.toml"
        write_toml(
            config_path,
            """
[registry.local]
url = "http://localhost:8000"

[profile.dev]
registry = "local"
workspace = "ws-id"
environment = "env-id"

[default]
profile = "dev"
""",
        )

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.registry is None

    def test_no_registry_preserves_target_roots(self, temp_stardag_dir, monkeypatch):
        """STARDAG_NO_REGISTRY still loads target roots from env."""
        monkeypatch.chdir(temp_stardag_dir.parent)
        monkeypatch.setenv("STARDAG_NO_REGISTRY", "1")
        monkeypatch.setenv("STARDAG_TARGET_ROOTS", '{"default": "/my/root"}')

        clear_config_cache()
        config = load_config(use_project_config=False)

        assert config.registry is None
        assert config.target.roots == {"default": "/my/root"}


class TestConfigContext:
    def test_config_with_context(self):
        """StardagConfig has context field."""
        config = StardagConfig(
            context=ConfigContext(profile="dev", registry_name="local"),
        )
        assert config.context.profile == "dev"
        assert config.context.registry_name == "local"

    def test_config_without_context_defaults(self):
        """StardagConfig defaults to empty context."""
        config = StardagConfig()
        assert config.context.profile is None
        assert config.context.registry_name is None


class TestRegistryConfig:
    def test_registry_config(self):
        """RegistryConfig holds canonical registry info."""
        config = RegistryConfig(
            url="https://api.stardag.com",
            workspace_id="ws-123",
            environment_id="env-456",
            auth=RegistryAuth(api_key=SecretStr("key123")),
        )
        assert config.url == "https://api.stardag.com"
        assert config.workspace_id == "ws-123"
        assert config.environment_id == "env-456"
        assert config.auth.api_key is not None
        assert config.auth.api_key.get_secret_value() == "key123"
        assert config.timeout == DEFAULT_API_TIMEOUT

    def test_registry_auth_defaults(self):
        """RegistryAuth fields default to None."""
        auth = RegistryAuth()
        assert auth.api_key is None
        assert auth.user_email is None
        assert auth.access_token is None

    def test_registry_auth_secrets_masked_in_repr(self):
        """SecretStr fields are masked in repr/str."""
        auth = RegistryAuth(
            api_key=SecretStr("sk_secret_key"), access_token=SecretStr("jwt_secret")
        )
        repr_str = repr(auth)
        assert "sk_secret_key" not in repr_str
        assert "jwt_secret" not in repr_str
        assert "**********" in repr_str


class TestGetConfig:
    def test_caches_result(self, temp_stardag_dir, monkeypatch):
        monkeypatch.chdir(temp_stardag_dir.parent)
        clear_config_cache()

        config1 = get_config()
        config2 = get_config()

        assert config1 is config2

    def test_clear_cache_forces_reload(self, temp_stardag_dir, monkeypatch):
        monkeypatch.chdir(temp_stardag_dir.parent)
        clear_config_cache()

        config1 = get_config()
        clear_config_cache()
        config2 = get_config()

        # After clearing cache, should be a new instance
        assert config1 is not config2


class TestProfileConfig:
    def test_required_fields(self):
        config = ProfileConfig(
            registry="local", workspace="my-workspace", environment="dev-env"
        )
        assert config.registry == "local"
        assert config.workspace == "my-workspace"
        assert config.environment == "dev-env"
