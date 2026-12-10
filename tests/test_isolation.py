"""A test run cannot reach the operator's data, keys or the network."""

import os
import socket
from pathlib import Path

import pytest

from tests.conftest import REAL_HOME


def test_home_is_not_the_operators():
    assert Path.home() != REAL_HOME


def test_the_data_folder_is_inside_the_temporary_home():
    from assistant import config

    assert config.SANDBOX_DIR.parent == Path.home()
    assert config.SPEAKER_VOICEPRINT_PATH.is_relative_to(Path.home())


def test_no_api_keys_are_loaded():
    from assistant import config

    assert config.GEMINI_API_KEY == ""
    assert config.GROQ_API_KEY == ""
    assert config.CEREBRAS_API_KEY == ""
    assert config.TAVILY_API_KEYS == []
    assert not [k for k, v in os.environ.items() if k.endswith("_API_KEY") and v]


@pytest.mark.parametrize("address", [("93.184.216.34", 80), ("example.com", 443)])
def test_the_internet_is_unreachable(address):
    with pytest.raises(OSError, match="blocked in tests"):
        socket.create_connection(address, timeout=1)


def test_loopback_still_works():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=2):
            pass
