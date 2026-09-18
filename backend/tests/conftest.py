import os
import socket

import pytest

# Prevent storage initialization from attempting AWS credential discovery.
os.environ["STORAGE"] = "local"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        raise AssertionError("Tests must not access the network")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
