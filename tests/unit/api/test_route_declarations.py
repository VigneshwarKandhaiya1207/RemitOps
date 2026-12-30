"""Every route under /api says who may call it. One that does not stops the API from starting."""

from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI, WebSocket
from starlette.responses import PlainTextResponse
from starlette.routing import BaseRoute, Mount, Route

from remitops.api.app import create_app
from remitops.api.permissions import (
    UndeclaredPermissionError,
    any_signed_in_user,
    check_declared,
    permissions_by_route,
    requires,
)
from remitops.api.session import signed_in
from remitops.core.settings import Settings


async def nothing() -> None: ...


def app_with(path: str, *dependencies: Any, router_dependencies: Any = ()) -> FastAPI:
    """An app with one GET route, on a router as in the real one."""
    router = APIRouter(dependencies=list(router_dependencies))
    router.get(path, dependencies=list(dependencies))(nothing)
    app = FastAPI(openapi_url=None)
    app.include_router(router)
    return app


def test_who_may_call_which_route(settings: Settings) -> None:
    # The whole API in one table: a pull request that changes who may do what changes it too.
    app = create_app(settings, checks={})

    assert permissions_by_route(app.routes) == {
        "GET /api/v1/me": ["any signed-in user"],
        "GET /api/v1/admin/policy": ["admin.policy"],
        "GET /api/v1/audit/verify": ["audit.read"],
        "POST /api/v1/runbooks/search": ["runbook.read"],
    }


# --- What counts as saying it ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("app", "expected"),
    [
        (app_with("/api/v1/x", requires("audit.read")), ["audit.read"]),
        (app_with("/api/v1/x", any_signed_in_user), ["any signed-in user"]),
        (app_with("/api/v1/x", router_dependencies=[requires("admin.users")]), ["admin.users"]),
        (
            app_with(
                "/api/v1/x",
                requires("audit.read"),
                router_dependencies=[requires("admin.users")],
            ),
            ["admin.users", "audit.read"],
        ),
    ],
    ids=["a-permission", "any-signed-in-user", "on-the-router", "both-are-needed"],
)
def test_a_route_that_says_who_may_call_it(app: FastAPI, expected: list[str]) -> None:
    check_declared(app.routes)

    assert permissions_by_route(app.routes) == {"GET /api/v1/x": expected}


def test_a_route_that_does_not_is_refused_by_name() -> None:
    with pytest.raises(UndeclaredPermissionError, match="GET /api/v1/forgotten"):
        check_declared(app_with("/api/v1/forgotten").routes)


def test_asking_for_a_session_is_not_enough() -> None:
    # The v1 router does that for every route, so it cannot show that someone thought about it.
    app = app_with("/api/v1/x", router_dependencies=[Depends(signed_in)])

    with pytest.raises(UndeclaredPermissionError):
        check_declared(app.routes)


def test_every_forgotten_route_is_named_at_once() -> None:
    routes = [*app_with("/api/v1/one").routes, *app_with("/api/v1/two").routes]

    with pytest.raises(UndeclaredPermissionError) as error:
        check_declared(routes)

    assert "/api/v1/one" in str(error.value)
    assert "/api/v1/two" in str(error.value)


# --- Ways around it --------------------------------------------------------------------------


def websocket() -> BaseRoute:
    router = APIRouter()

    @router.websocket("/api/v1/live")
    async def live(socket: WebSocket) -> None: ...

    return router.routes[0]


@pytest.mark.parametrize(
    "route",
    [
        Mount("/api/v1/files", app=PlainTextResponse("x")),
        Mount("/api", app=PlainTextResponse("x")),
        Route("/api/v1/plain", endpoint=lambda request: PlainTextResponse("x")),
        websocket(),
        *app_with("/api/v2/x").routes,
    ],
    ids=["mounted-app", "mounted-above-v1", "plain-route", "websocket", "next-version"],
)
def test_other_kinds_of_routes_do_not_slip_through(route: BaseRoute) -> None:
    with pytest.raises(UndeclaredPermissionError):
        check_declared([route])


def test_a_second_route_with_the_same_path_does_not_hide_the_first() -> None:
    # The first one answers, so it is the one that counts.
    first, second = app_with("/api/v1/x"), app_with("/api/v1/x", requires("audit.read"))

    with pytest.raises(UndeclaredPermissionError):
        check_declared([*first.routes, *second.routes])


@pytest.mark.parametrize("path", ["/healthz", "/auth/login", "/apidocs"])
def test_routes_outside_the_api_are_left_alone(path: str) -> None:
    # Health and sign-in work without a session, on purpose.
    check_declared(app_with(path).routes)


# --- The real app ----------------------------------------------------------------------------


def test_the_api_does_not_start_with_a_forgotten_route(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(signed_in)])
    router.get("/forgotten")(nothing)
    monkeypatch.setattr("remitops.api.app.v1_router", router)

    with pytest.raises(UndeclaredPermissionError, match="GET /api/v1/forgotten"):
        create_app(settings, checks={})
