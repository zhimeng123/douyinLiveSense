from pathlib import Path

from douyin_live_sense.app import client_ip
from douyin_live_sense.config import Settings


def make_settings(trust_proxy=True):
    return Settings(data_dir=Path("/tmp/does-not-matter"), trust_proxy=trust_proxy)


def scope_with(value: str | None, client=("3.3.3.3", 1234)):
    headers = [] if value is None else [(b"x-forwarded-for", value.encode())]
    return {"headers": headers, "client": client}


def test_uses_last_forwarded_hop():
    assert client_ip(scope_with("1.1.1.1, 2.2.2.2"), make_settings()) == "2.2.2.2"


def test_falls_back_to_socket_peer_when_header_missing():
    assert client_ip(scope_with(None), make_settings()) == "3.3.3.3"


def test_ignores_forwarded_header_when_proxy_not_trusted():
    assert client_ip(scope_with("1.1.1.1"), make_settings(False)) == "3.3.3.3"
