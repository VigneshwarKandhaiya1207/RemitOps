"""Verifying the edge's certificate against the local CA, never by switching verification off."""

import os
import ssl
from functools import cache

import pytest


@cache
def tls_context() -> ssl.SSLContext:
    """A context that trusts only the local CA (infra/tls/export/remitops-local-ca.crt)."""
    path = os.environ.get("REMITOPS_TLS_CA")
    if not path:
        pytest.skip("set REMITOPS_TLS_CA to the local CA certificate to run the HTTPS tests")
    return ssl.create_default_context(cafile=path)
