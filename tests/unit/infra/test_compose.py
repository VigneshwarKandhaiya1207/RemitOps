"""infra/compose.yaml, checked as data: who holds which sign-in secret, and what starts when.

The values that have to agree across files (the issuer, the redirect URI, the client secret) are
compared here, because a mismatch only shows up as a login that fails.
"""

import json
from functools import cache
from pathlib import Path
from typing import Any

import pytest
import yaml

INFRA_DIR = Path(__file__).resolve().parents[3] / "infra"


@cache
def services() -> dict[str, Any]:
    with (INFRA_DIR / "compose.yaml").open(encoding="utf-8") as file:
        data: dict[str, Any] = yaml.safe_load(file)["services"]
    return data


@cache
def observability() -> dict[str, Any]:
    with (INFRA_DIR / "compose.observability.yaml").open(encoding="utf-8") as file:
        data: dict[str, Any] = yaml.safe_load(file)["services"]
    return data


def environment(service: str) -> dict[str, str]:
    values: dict[str, str] = services()[service].get("environment", {})
    return values


def test_only_the_api_holds_the_sign_in_secrets() -> None:
    holders = {
        service
        for service in services()
        for name in environment(service)
        if name.startswith(("REMITOPS_SESSION__", "REMITOPS_OIDC__"))
    }

    assert holders == {"api"}


def test_the_api_and_keycloak_share_one_client_secret() -> None:
    secret = environment("api")["REMITOPS_OIDC__CLIENT_SECRET"]

    assert secret == environment("keycloak")["REMITOPS_KEYCLOAK_BFF_SECRET"]
    assert secret.startswith("${REMITOPS_KEYCLOAK_BFF_SECRET:?")  # required, never a literal


def test_the_issuer_is_keycloaks_public_address() -> None:
    public = environment("keycloak")["KC_HOSTNAME"]

    assert environment("api")["REMITOPS_OIDC__ISSUER"] == f"{public}/realms/remitops"


def test_the_api_reaches_keycloak_inside_the_docker_network() -> None:
    internal = environment("api")["REMITOPS_OIDC__INTERNAL_URL"]

    assert internal == "http://keycloak:8080/realms/remitops"


def test_the_redirect_uri_is_the_one_keycloak_allows() -> None:
    realm = json.loads((INFRA_DIR / "keycloak" / "realm-remitops.json").read_text("utf-8"))
    bff = next(client for client in realm["clients"] if client["clientId"] == "remitops-bff")

    assert [environment("api")["REMITOPS_OIDC__REDIRECT_URI"]] == bff["redirectUris"]


# --- The policy ------------------------------------------------------------------------------


def test_the_api_starts_only_after_the_policy_and_the_sources_are_recorded() -> None:
    *_, script = services()["setup"]["command"]

    # Joined with &&: the first step that fails stops the rest, and with it the deployment.
    assert script.split(" && ") == [
        "python -m remitops.core.db_bootstrap",
        "alembic upgrade head",
        "python -m remitops.harness.policy_versions",
        "python -m remitops.knowledge.registry",
    ]
    assert services()["api"]["depends_on"]["setup"] == {
        "condition": "service_completed_successfully"
    }


def test_setup_and_the_api_use_the_policy_inside_one_image() -> None:
    # Both read the copy in the image, so what was recorded is what runs.
    dockerfile = (INFRA_DIR.parent / "Dockerfile").read_text("utf-8")

    assert "COPY policy ./policy" in dockerfile.splitlines()
    assert services()["setup"]["image"] == services()["api"]["image"]
    for service in ("setup", "api"):
        assert "volumes" not in services()[service]
        assert "REMITOPS_POLICY_PATH" not in environment(service)


@pytest.mark.parametrize("service", ["keycloak", "neo4j"])
def test_slow_starting_services_get_five_minutes_before_they_count_as_failed(
    service: str,
) -> None:
    # Both are Java services. On a busy computer, a first start took almost 7 minutes; with less
    # time, Compose gives up and starts nothing that depends on them. A start period does not slow
    # a normal start: waiting ends as soon as the service is healthy.
    healthcheck = services()[service]["healthcheck"]

    assert healthcheck["start_period"] == "300s"


# --- Flower ----------------------------------------------------------------------------------


def test_flower_runs_only_with_the_observability_overlay() -> None:
    # About 70 MB: started with the other observability tools, not with every stack.
    assert "flower" not in services()
    assert "flower" in observability()


def test_flower_is_reached_only_through_the_edge() -> None:
    # No published port: Traefik, after the API's check, is the only way in.
    assert "ports" not in observability()["flower"]


def test_flower_runs_from_the_api_image_under_its_prefix_watching_the_workers_broker() -> None:
    # Flower needs only the broker, not the application's settings: it holds no database
    # password, no graph password and no sign-in secret.
    flower = observability()["flower"]
    broker = environment("api")["REMITOPS_REDIS__CORE_URL"]

    assert flower["image"] == services()["api"]["image"]
    assert flower["command"] == [
        "celery",
        f"--broker={broker}",
        "flower",
        "--url_prefix=ops/flower",
        "--port=5555",
    ]
    assert "environment" not in flower


# --- Who may write runbooks --------------------------------------------------------------------


def test_only_the_bulk_worker_and_setup_hold_the_ingestion_credentials() -> None:
    holders = {name for name in services() if "REMITOPS_DB__INGEST_URL" in environment(name)}

    # setup runs the embedding model switch (S2-7c), which counts the chunks without a vector as
    # the ingest role, read-only: the migrator may not read chunks.
    assert holders == {"setup", "worker-bulk"}
    assert "environment" not in observability()["flower"]


# --- Who may call the embedding provider ------------------------------------------------------


EMBEDDING_MODEL = (
    "REMITOPS_EMBEDDINGS__PROVIDER",
    "REMITOPS_EMBEDDINGS__MODEL",
    "REMITOPS_EMBEDDINGS__DIMENSIONS",
)


def test_only_the_api_and_the_bulk_worker_hold_the_embedding_key() -> None:
    # The bulk worker embeds chunks (S2-7b); the API embeds each question (S2-8b). A third holder
    # needs a change here.
    holders = {
        name for name in services() if "REMITOPS_EMBEDDINGS__OPENAI_API_KEY" in environment(name)
    }

    assert holders == {"api", "worker-bulk"}
    assert "environment" not in observability()["flower"]


def test_the_api_and_the_bulk_worker_are_configured_for_the_same_embedding_model() -> None:
    # The API embeds questions with the registry's active model; the configured one tells it
    # which provider and key to use, and is what the bulk worker fills.
    api, bulk = environment("api"), environment("worker-bulk")

    assert {name: api[name] for name in EMBEDDING_MODEL} == {
        name: bulk[name] for name in EMBEDDING_MODEL
    }
    assert api["REMITOPS_EMBEDDINGS__OPENAI_API_KEY"] == bulk["REMITOPS_EMBEDDINGS__OPENAI_API_KEY"]


def test_the_bulk_worker_connects_as_the_ingestion_role() -> None:
    url = environment("worker-bulk")["REMITOPS_DB__INGEST_URL"]

    role = "remitops_ingest:${REMITOPS_BOOTSTRAP_INGEST_PASSWORD"
    assert url.startswith(f"postgresql+psycopg://{role}")
    assert url.endswith("@postgres:5432/postgres")


def test_setup_creates_the_ingestion_role() -> None:
    assert "REMITOPS_BOOTSTRAP_INGEST_PASSWORD" in environment("setup")


def test_setup_records_the_sources_file_inside_the_image() -> None:
    # The registry is written from the reviewed copy in the image, as the policy is.
    dockerfile = (INFRA_DIR.parent / "Dockerfile").read_text("utf-8")

    assert "COPY sources ./sources" in dockerfile.splitlines()
    assert "REMITOPS_SOURCES_PATH" not in environment("setup")
