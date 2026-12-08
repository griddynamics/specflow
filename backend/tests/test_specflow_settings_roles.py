"""AC-1.1: required bindings per role, one error for everything, no values leaked."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

import settings as settings_module
from graph.stores.config import StoreConfig
from runtime_defaults_support import RUNTIME_DEFAULTS
from settings import (
    ConfigurationError,
    DatabaseSettings,
    GraphBuildSettings,
    load_settings,
)

# Written out literally, so a change to the code under test cannot shrink the matrix.
DATABASE = (
    "DATABASE_HOST",
    "DATABASE_NAME",
    "DATABASE_USER",
    "DATABASE_PASSWORD",
)
TEMPORAL = ("TEMPORAL_ADDRESS", "TEMPORAL_NAMESPACE")
NEO4J = ("GRAPH_STORE_URI", "GRAPH_STORE_USER", "GRAPH_STORE_PASSWORD")
AUTH = ("OIDC_ISSUER", "AUTH_ALLOWED_EMAIL_DOMAINS")
GATEWAY = ("LLM_GATEWAY_URL", "LLM_GATEWAY_API_KEY")  # read by the graph build of the api only

REQUIRED = {
    "migrate": ("APP_ENV", *DATABASE),
    "api": ("APP_ENV", *DATABASE, *AUTH, *TEMPORAL, *NEO4J),
    "worker": ("APP_ENV", *DATABASE, *TEMPORAL, *NEO4J),
}
# What a role must not need: removing it keeps the role loadable.
NOT_NEEDED = {
    "migrate": ("DATABASE_PORT", *AUTH, *TEMPORAL, *NEO4J, *GATEWAY, "AGENT_MODEL", "DATABASE_AGENT_PASSWORD"),
    "api": (
        "DATABASE_AGENT_PASSWORD",
        "AGENT_MODEL",
        *GATEWAY,
        # optional: a default exists
        "DATABASE_PORT",
    ),
    "worker": (*AUTH, *GATEWAY, "AGENT_MODEL", "DATABASE_AGENT_PASSWORD", "DATABASE_PORT"),
}


@pytest.mark.parametrize("role", ["api", "worker", "migrate"])
def test_each_role_loads_from_a_valid_environment(role, valid_env):
    settings = load_settings(role, valid_env)

    assert settings.role == role
    assert settings.app.app_env == "local"
    assert settings.app.api_port == int(valid_env["API_PORT"])
    assert isinstance(settings.database, DatabaseSettings)


def test_bindings_present_per_role(valid_env):
    api = load_settings("api", valid_env)
    worker = load_settings("worker", valid_env)
    migrate = load_settings("migrate", valid_env)

    assert api.auth and api.temporal and api.graph_store
    assert api.agent_database is None
    assert worker.temporal and worker.graph_store and worker.agent_database and worker.auth is None
    assert migrate.agent_database is not None
    assert (migrate.auth, migrate.temporal, migrate.graph_store) == (None,) * 3


@pytest.mark.parametrize(
    ("role", "variable"),
    [(role, name) for role, names in REQUIRED.items() for name in names],
)
def test_a_missing_required_variable_is_reported(role, variable, valid_env):
    del valid_env[variable]

    with pytest.raises(ConfigurationError) as raised:
        load_settings(role, valid_env)

    assert raised.value.variables == (variable,)


@pytest.mark.parametrize(
    ("role", "variable"),
    [(role, name) for role, names in NOT_NEEDED.items() for name in names],
)
def test_a_binding_the_role_does_not_need_may_be_absent(role, variable, valid_env):
    valid_env.pop(variable, None)

    load_settings(role, valid_env)


@pytest.mark.parametrize("role", ["api", "worker", "migrate"])
def test_everything_wrong_is_reported_in_one_error(role):
    with pytest.raises(ConfigurationError) as raised:
        load_settings(role, {})

    assert set(raised.value.variables) >= set(REQUIRED[role])
    assert len(raised.value.variables) == len(set(raised.value.variables))


def test_invalid_values_and_missing_ones_share_one_error(valid_env):
    valid_env["API_PORT"] = "not-a-port"
    valid_env["APP_ENV"] = "staging"
    del valid_env["GRAPH_STORE_URI"]
    valid_env["WORKER_QUEUES"] = "parse,other"

    with pytest.raises(ConfigurationError) as raised:
        load_settings("api", valid_env)

    assert set(raised.value.variables) == {"API_PORT", "APP_ENV", "GRAPH_STORE_URI", "WORKER_QUEUES"}


def test_the_message_names_variables_and_never_values(valid_env):
    canary = "s3cr3t-value-XYZ"
    valid_env["API_PORT"] = canary
    valid_env.update({"DATABASE_PASSWORD": "  "})
    valid_env["AUTH_DEV_SIGNING_KEY"] = canary  # a stale name: ignored, never echoed
    valid_env["TEMPORAL_API_KEY"] = canary

    with pytest.raises(ConfigurationError) as raised:
        load_settings("api", valid_env)

    text = f"{raised.value} {raised.value!r} {raised.value.variables}"
    assert canary not in text
    assert "API_PORT" in text
    assert "DATABASE_PASSWORD" in text


def test_the_environment_mapping_is_the_only_source(clean_specflow_env, valid_env):
    for name, value in valid_env.items():
        clean_specflow_env.setenv(name, value)

    with pytest.raises(ConfigurationError) as raised:
        load_settings("migrate", {"APP_ENV": "local"})

    assert set(raised.value.variables) == set(DATABASE)


def test_without_a_mapping_the_process_environment_is_used(clean_specflow_env, valid_env):
    for name, value in valid_env.items():
        clean_specflow_env.setenv(name, value)

    assert load_settings("migrate").database.host == "localhost"


def test_secrets_are_secret_strings_and_never_render(valid_env):
    settings = load_settings("worker", valid_env)

    assert isinstance(settings.database.password, SecretStr)
    assert isinstance(settings.graph_store.password, SecretStr)
    rendered = repr(settings)
    for secret in ("db-pass-9f1c", "agent-pass-7b2d", "neo-pass-4e8a"):
        assert secret not in rendered


def test_defaults(valid_env):
    settings = load_settings("worker", valid_env)

    assert settings.temporal.queue_parse == "specflow-parse"
    assert settings.temporal.queue_agents == "specflow-agents"
    assert settings.temporal.worker_queues == ("parse", "agents")
    assert settings.graph_store.name == "neo4j"
    api = load_settings("api", {k: v for k, v in valid_env.items() if k != "AUTH_JWKS_URL"})
    assert api.auth.api_audience == "specflow-api"
    assert api.auth.api_client_ids == ("specflow-web",)
    assert api.auth.allowed_email_domains == ("example.com",)
    assert api.auth.jwks_url is None


def test_blank_optional_variables_fall_back_to_their_defaults(valid_env):
    valid_env.update(
        API_PORT="",
        AUTH_JWKS_URL="",
        AUTH_API_AUDIENCE="",
        AUTH_API_CLIENT_IDS="",
        GRAPH_STORE_NAME="",
        TEMPORAL_API_KEY="",
        DATABASE_AGENT_USER="",
    )

    api = load_settings("api", valid_env)

    assert api.app.api_port == RUNTIME_DEFAULTS["API_PORT"]
    assert api.auth.jwks_url is None
    assert api.auth.api_audience == "specflow-api"
    assert api.auth.api_client_ids == ("specflow-web",)
    assert api.graph_store.name == "neo4j"
    assert api.temporal.api_key is None


def test_the_worker_without_the_agents_queue_does_not_need_the_graph_store(valid_env):
    for name in NEO4J:
        del valid_env[name]
    valid_env["WORKER_QUEUES"] = "parse"

    worker = load_settings("worker", valid_env)

    assert worker.graph_store is None


def test_queue_options_replace_worker_queues(valid_env):
    valid_env["WORKER_QUEUES"] = "agents"
    for name in NEO4J:
        del valid_env[name]

    worker = load_settings("worker", valid_env, queues=["parse"])

    assert worker.temporal.worker_queues == ("parse",)
    with pytest.raises(ConfigurationError) as raised:
        load_settings("worker", valid_env, queues=["agents"])
    assert "GRAPH_STORE_URI" in raised.value.variables


def test_no_role_reads_the_agent_password_or_the_removed_summariser_settings(valid_env):
    assert not hasattr(settings_module, "AgentRunSettings")
    assert not hasattr(settings_module, "AgentSettings")
    assert not hasattr(settings_module.AgentDatabaseSettings, "as_database_settings")
    assert set(settings_module.AgentDatabaseSettings.model_fields) == {"user"}
    for role in ("api", "worker", "migrate"):
        bindings = vars(load_settings(role, valid_env))
        assert "agent_run" not in bindings and "agent" not in bindings


def test_the_agent_database_role_name_is_all_a_role_keeps(valid_env):
    assert load_settings("migrate", valid_env).agent_database.user == "agent_user"
    assert load_settings("worker", valid_env).agent_database.user == "agent_user"
    assert load_settings("api", valid_env).agent_database is None


def test_graph_store_settings_map_onto_the_store_config(valid_env):
    config = load_settings("api", valid_env).graph_store.to_store_config()

    assert isinstance(config, StoreConfig)
    assert (config.backend, config.uri, config.user, config.name) == (
        "neo4j",
        "bolt://localhost:7687",
        "neo4j",
        "neo4j",
    )
    assert (config.admin_uri, config.pool_size) == (None, None)
    assert config.password.get_secret_value() == "neo-pass-4e8a"
    assert "neo-pass-4e8a" not in repr(config)


def test_langfuse_is_enabled_only_with_both_keys(valid_env):
    assert load_settings("api", valid_env).langfuse.enabled is False
    valid_env["LANGFUSE_PUBLIC_KEY"] = "pk"
    assert load_settings("api", valid_env).langfuse.enabled is False
    valid_env.update({"LANGFUSE_SECRET_KEY": "sk", "LANGFUSE_BASE_URL": "http://localhost:3000"})

    langfuse = load_settings("api", valid_env).langfuse

    assert langfuse.enabled is True
    assert langfuse.base_url == "http://localhost:3000"


def test_enabled_langfuse_requires_a_base_url(valid_env):
    valid_env.update({"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"})

    with pytest.raises(ConfigurationError) as raised:
        load_settings("api", valid_env)

    assert raised.value.variables == ("LANGFUSE_BASE_URL",)


def test_an_unknown_role_is_a_programming_error(valid_env):
    with pytest.raises(ValueError, match="Unknown role"):
        load_settings("check", valid_env)


def test_the_code_defaults_of_the_public_contract(valid_env):
    for name in ("DATABASE_PORT", "OIDC_ISSUER"):
        valid_env.pop(name)

    api = load_settings("api", {**valid_env, "OIDC_ISSUER": "https://idp.example.com/realms/app"})

    assert api.database.port == 5432
    assert api.auth.issuer == "https://idp.example.com/realms/app"


def test_the_embedding_dimension_defaults_to_1536(valid_env):
    env = {**valid_env, "GRAPH_LLM_MODEL": "a", "GRAPH_SMALL_MODEL": "b", "GRAPH_EMBEDDING_MODEL": "c"}

    assert GraphBuildSettings(**env).embedding_dim == RUNTIME_DEFAULTS["GRAPH_EMBEDDING_DIM"]
