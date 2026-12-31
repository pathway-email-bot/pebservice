"""Unit-test safety net: no unit test may reach the real Firestore database.

service/main.py imports `firestore_client` as a top-level module. A test that
forgets to patch one of its functions would otherwise open a real client when
credentials are present on the machine. Tests of firestore_client itself
import it as `service.firestore_client` and patch its client themselves.
"""

import pytest


@pytest.fixture(autouse=True)
def _no_real_firestore(monkeypatch):
    import firestore_client

    def _refuse():
        raise RuntimeError("Firestore is not available in unit tests")

    monkeypatch.setattr(firestore_client, "get_firestore_client", _refuse)
