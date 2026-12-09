"""The graph store binding: GRAPH_STORE_* names, the PostgreSQL default and its DATABASE_* reuse, guards."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from graph.stores.config import StoreConfig
from settings import GRAPH_BUILD_SWITCHES, GraphStoreSettings, load_settings
from test_specflow_settings_guards import deployed, refused


def _primary(env: dict[str, str], extra: dict[str, str] | None = None) -> dict[str, str]:
    """``env`` with the store given by its own GRAPH_STORE_* login."""

    env.update(
        {
            "GRAPH_STORE_URI": "postgresql://graph.example.test:5432/graphs",
            "GRAPH_STORE_USER": "graph-user",
            "GRAPH_STORE_PASSWORD": "graph-pass-1d2e",
        }
    )
    env.update(extra or {})
    return env


def _unset_store(env: dict[str, str]) -> dict[str, str]:
    """``env`` without any GRAPH_STORE* variable."""

    for name in ("GRAPH_STORE", "GRAPH_STORE_URI", "GRAPH_STORE_USER", "GRAPH_STORE_PASSWORD"):
        env.pop(name, None)
    return env


def test_no_graph_store_name_is_a_graph_build_switch():
    assert [name for name in GRAPH_BUILD_SWITCHES if name.startswith("GRAPH_STORE")] == []
    assert GraphStoreSettings.variables() and not set(GraphStoreSettings.variables()) & set(GRAPH_BUILD_SWITCHES)


def test_an_unset_store_is_postgres_on_the_database_connection(valid_env):
    config = load_settings("api", _unset_store(valid_env)).graph_store.to_store_config()

    assert isinstance(config, StoreConfig)
    assert (config.backend, config.uri, config.user, config.name) == (
        "postgres",
        "postgresql://localhost:5433/specgraph",
        "app_user",
        "graph",
    )
    assert config.password.get_secret_value() == "db-pass-9f1c"


def test_the_store_binding_reads_its_own_names(valid_env):
    store = load_settings("api", _primary(valid_env)).graph_store

    assert (store.backend, store.uri, store.user, store.name) == (
        "postgres",
        "postgresql://graph.example.test:5432/graphs",
        "graph-user",
        "graph",
    )
    assert isinstance(store.password, SecretStr)
    assert "graph-pass-1d2e" not in repr(store)


@pytest.mark.parametrize("backend", ["neo4j", "arcadedb"])
def test_a_removed_store_is_refused_like_any_unknown_backend(valid_env, backend):
    assert refused("api", _primary(valid_env, {"GRAPH_STORE": backend})) == ("GRAPH_STORE",)


def test_neo4j_variables_are_ignored_like_any_unknown_variable(valid_env):
    env = _unset_store(valid_env)
    env.update({"NEO4J_URI": "bolt://old.example.test:7687", "NEO4J_USER": "old", "NEO4J_PASSWORD": "old-pass-5a1b"})

    config = load_settings("api", env).graph_store.to_store_config()

    assert (config.backend, config.user) == ("postgres", "app_user")
    assert "old" not in config.uri and config.password.get_secret_value() == "db-pass-9f1c"


def test_the_admin_uri_of_a_removed_store_is_ignored_like_any_unknown_variable(valid_env):
    env = _unset_store(valid_env)
    env["GRAPH_STORE_ADMIN_URI"] = "http://admin.example.test:2480"

    config = load_settings("api", env).graph_store.to_store_config()

    assert (config.backend, config.user) == ("postgres", "app_user")
    assert "admin.example.test" not in repr(config) and "admin_uri" not in StoreConfig.model_fields


@pytest.mark.parametrize("backend", ["postgres", "tigergraph"])
def test_the_backends_take_their_own_names(valid_env, backend):
    env = _primary(valid_env, {"GRAPH_STORE": backend})
    env.update(GRAPH_STORE_POOL_SIZE="7", GRAPH_STORE_NAME="shop")

    config = load_settings("api", env).graph_store.to_store_config()

    assert (config.backend, config.name, config.pool_size) == (backend, "shop", 7)


def test_an_unknown_backend_and_a_bad_pool_size_are_refused_by_name(valid_env):
    env = _primary(valid_env, {"GRAPH_STORE": "mysql", "GRAPH_STORE_POOL_SIZE": "0"})

    assert refused("api", env) == ("GRAPH_STORE",)
    env["GRAPH_STORE"] = "postgres"
    assert refused("api", env) == ("GRAPH_STORE_POOL_SIZE",)


def test_blank_optional_names_fall_back_to_the_defaults(valid_env):
    env = _unset_store(valid_env)
    env.update({"GRAPH_STORE": "", "GRAPH_STORE_NAME": "", "GRAPH_STORE_POOL_SIZE": ""})

    config = load_settings("api", env).graph_store.to_store_config()

    assert (config.backend, config.name, config.pool_size) == ("postgres", "graph", None)


def test_postgres_without_a_uri_reuses_the_database_connection(valid_env):
    valid_env["GRAPH_STORE"] = "postgres"

    config = load_settings("api", valid_env).graph_store.to_store_config()

    assert (config.backend, config.uri, config.user, config.name) == (
        "postgres",
        "postgresql://localhost:5433/specgraph",
        "app_user",
        "graph",
    )
    assert config.password.get_secret_value() == "db-pass-9f1c"
    assert "db-pass-9f1c" not in config.uri


def test_postgres_without_a_uri_takes_its_whole_login_from_the_database(valid_env):
    valid_env.update(
        {
            "GRAPH_STORE": "postgres",
            "GRAPH_STORE_NAME": "graph2",
            "GRAPH_STORE_USER": "graph_role",
            "GRAPH_STORE_PASSWORD": "graph-pass-1d2e",
        }
    )

    config = load_settings("api", valid_env).graph_store.to_store_config()

    assert (config.user, config.name) == ("app_user", "graph2")
    assert config.password.get_secret_value() == "db-pass-9f1c"


def test_postgres_with_a_uri_keeps_its_own_login(valid_env):
    valid_env.update(
        {
            "GRAPH_STORE": "postgres",
            "GRAPH_STORE_URI": "postgresql://graph.example.test:5432/graphs",
            "GRAPH_STORE_USER": "graph_role",
            "GRAPH_STORE_PASSWORD": "graph-pass-1d2e",
        }
    )

    config = load_settings("api", valid_env).graph_store.to_store_config()

    assert (config.user, config.uri) == ("graph_role", "postgresql://graph.example.test:5432/graphs")
    assert config.password.get_secret_value() == "graph-pass-1d2e"


@pytest.mark.parametrize("backend", ["tigergraph"])
def test_the_other_stores_still_require_and_use_the_graph_password(valid_env, backend):
    config = load_settings("api", _primary(valid_env, {"GRAPH_STORE": backend})).graph_store.to_store_config()
    assert config.password.get_secret_value() == "graph-pass-1d2e"

    env = _primary(valid_env, {"GRAPH_STORE": backend})
    del env["GRAPH_STORE_PASSWORD"]
    assert "GRAPH_STORE_PASSWORD" in refused("api", env)


def test_postgres_with_a_uri_needs_its_own_credentials(valid_env):
    valid_env.update(GRAPH_STORE="postgres", GRAPH_STORE_URI="postgresql://graph.example.test:5432/graphs")

    assert set(refused("api", valid_env)) == {"GRAPH_STORE_USER", "GRAPH_STORE_PASSWORD"}


def test_postgres_reuse_does_not_hide_the_database_refusal(valid_env):
    valid_env.update(GRAPH_STORE="postgres")
    del valid_env["DATABASE_HOST"]

    assert refused("api", valid_env) == ("DATABASE_HOST",)


def test_a_blank_store_password_is_refused_outside_local(valid_env):
    env = deployed(_primary(valid_env))
    env["GRAPH_STORE_PASSWORD"] = ""

    assert refused("api", env) == ("GRAPH_STORE_PASSWORD",)


def test_a_blank_store_password_is_accepted_locally(valid_env):
    config = load_settings("api", _primary(valid_env, {"GRAPH_STORE_PASSWORD": ""})).graph_store.to_store_config()
    assert config.password.get_secret_value() == ""


def test_a_store_that_needs_its_own_login_is_required_by_the_store_roles_only(valid_env):
    valid_env["GRAPH_STORE"] = "tigergraph"
    assert set(refused("api", valid_env)) == {"GRAPH_STORE_URI", "GRAPH_STORE_USER", "GRAPH_STORE_PASSWORD"}
    assert load_settings("worker", valid_env).graph_store is None
    assert load_settings("migrate", valid_env).graph_store is None
