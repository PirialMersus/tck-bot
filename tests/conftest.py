import os
import socket

import pytest

os.environ["PYTHON_DOTENV_DISABLED"] = "1"
for key in (
    "BOT_TOKEN",
    "GEMINI_API_KEY",
    "ORS_API_KEY",
    "TG_SESSION",
    "WEBAPP_URL",
    "RENDER_EXTERNAL_URL",
    "ALLOWED_USER_ID",
    "GROUPS",
    "TG_API_ID",
    "TG_API_HASH",
    "RESTRICT_TO_ALLOWED_USER",
    "REQUIRE_WEBAPP_AUTH",
    "SNAPSHOT_SECRET",
):
    os.environ[key] = ""


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    original = socket.socket.connect

    def connect(sock, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError("External connection in offline test")
        return original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
