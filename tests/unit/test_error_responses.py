"""Every error response must be readable by the browser that asked for it.

The bug this pins down produced a lie in the console. A duplicate invoice tripped
`uq_invoice_vendor_number` at commit time — inside the `get_db` dependency's
teardown, *after* the route returned — so it escaped the routing layer entirely
and was rendered by Starlette's `ServerErrorMiddleware`, which sits outside
`CORSMiddleware`. The 500 went out with no `Access-Control-Allow-Origin` header,
the browser refused to expose it to JavaScript, and the only thing the developer
saw was:

    Access to fetch at 'http://localhost:8000/api/invoices/...' has been blocked
    by CORS policy: No 'Access-Control-Allow-Origin' header is present

A CORS misconfiguration that is not one, hiding a constraint violation that is.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from starlette.middleware.cors import CORSMiddleware

from app.core.errors import ConflictError
from app.main import app

ORIGIN = "http://localhost:3000"


@pytest.fixture(scope="module")
def client() -> TestClient:
    """The real app, with routes that fail in each way that matters.

    Registered on the application under test rather than on a stand-in, because
    the thing being tested *is* this app's middleware order.
    """

    @app.get("/__test__/unhandled")
    async def _unhandled() -> None:
        raise RuntimeError("kaboom")

    @app.get("/__test__/integrity")
    async def _integrity() -> None:
        raise IntegrityError(
            "UPDATE invoice SET vendor_id=...",
            {},
            Exception(
                'duplicate key value violates unique constraint '
                '"uq_invoice_vendor_number"'
            ),
        )

    @app.get("/__test__/conflict")
    async def _conflict() -> None:
        raise ConflictError("Already pushed.")

    return TestClient(app, raise_server_exceptions=False)


def test_catch_unhandled_sits_inside_cors():
    """Ordering is the fix; assert it directly so a reshuffle cannot undo it."""
    names = [m.cls.__name__ for m in app.user_middleware]
    cors_index = names.index(CORSMiddleware.__name__)
    # `user_middleware[0]` is outermost. Anything after CORS runs inside it, and
    # its responses therefore travel back out through the CORS layer.
    assert cors_index < len(names) - 1, (
        "no middleware runs inside CORSMiddleware; an unhandled exception would "
        "again produce a 500 with no Access-Control-Allow-Origin header"
    )


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/__test__/unhandled", 500),
        ("/__test__/integrity", 409),
        ("/__test__/conflict", 409),
    ],
)
def test_error_responses_carry_cors_headers(client, path, status):
    response = client.get(path, headers={"Origin": ORIGIN})

    assert response.status_code == status
    assert response.headers.get("access-control-allow-origin") == ORIGIN, (
        f"{path} answered {status} without a CORS header — the browser reports "
        "this as 'Failed to fetch' and the real error is invisible"
    )


def test_unhandled_error_leaks_nothing(client):
    body = client.get("/__test__/unhandled", headers={"Origin": ORIGIN}).json()
    assert body["error"]["code"] == "internal_error"
    assert "kaboom" not in str(body)


def test_integrity_error_is_named_for_the_constraint_it_broke(client):
    """A 409 the reviewer can act on, not the driver's row-quoting message."""
    body = client.get("/__test__/integrity", headers={"Origin": ORIGIN}).json()

    assert body["error"]["code"] == "conflict"
    assert "already exists for this vendor" in body["error"]["message"]
    # The driver's text quotes the offending row, which is invoice data.
    assert "uq_invoice_vendor_number" not in body["error"]["message"]
