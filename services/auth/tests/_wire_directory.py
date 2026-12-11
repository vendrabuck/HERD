"""A directory on an in-memory wire, under the REAL ldap3 client.

ldap3's `MOCK_SYNC` strategy (tests/_mock_directory.py) answers every operation
itself and never reaches the code in `ldap3/strategy/base.py` that reads a
referral result (`BaseStrategy.get_response`, then `do_operation_on_referral`
and `create_referral_connection`, which build a second `Server` and
`Connection`). This harness keeps all of that and replaces only the network:

- `Server.candidate_addresses` returns one address built from the server's own
  host and port, so no name is ever looked up;
- `BaseStrategy._open_socket` records the (host, port) every connection opens
  and attaches a `WireSocket` instead of a socket; a host the test did not
  script is recorded and then refused, so nothing can reach a real network. An
  `ldaps://` connection is recorded and refused too: no TLS handshake runs here,
  so a StartTLS can be answered with a failure or a referral but never succeed.

Everything between is ldap3's own: the request is BER-encoded by ldap3 and sent
through `sendall`, read here (the message id, the operation, a bind's DN and
password, a search's base), answered with BER bytes built here, and read back
by ldap3's `receiving`, its decoder (the fast one, or pyasn1 when the connection
asks for it), and its referral handling. A test therefore sees what the library
does with an answer, including
any connection the library opens on its own: `opened` lists every one, and
`binds` every bind with the host it went to and the password it carried.

`script(host)` returns the `Host` that answers for one host; set its fields to
script binds, searches, and StartTLS. The answers are LDAP results by code
(0 is success, 10 is a referral), entries, and search result references.
"""

from __future__ import annotations

import socket
from collections.abc import Callable
from dataclasses import dataclass, field

from ldap3 import Server
from ldap3.core.results import RESULT_SUCCESS
from ldap3.strategy.base import BaseStrategy

CONFIGURED_HOST = "directory.test"
OTHER_HOST = "elsewhere.test"
OTHER_URI = f"ldap://{OTHER_HOST}:389/dc=example,dc=com"


# ---------------------------------------------------------------------------
# BER, just enough of RFC 4511's responses for these tests.
# ---------------------------------------------------------------------------


def _length(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    body = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(body)]) + body


def _tlv(tag: int, content: bytes) -> bytes:
    return bytes([tag]) + _length(len(content)) + content


def _integer(tag: int, value: int) -> bytes:
    return _tlv(tag, value.to_bytes(max(1, (value.bit_length() + 8) // 8), "big", signed=True))


def _octets(value: str | bytes, tag: int = 0x04) -> bytes:
    return _tlv(tag, value.encode() if isinstance(value, str) else value)


def _result(code: int, referrals: tuple[str, ...] = ()) -> bytes:
    """The LDAPResult fields: resultCode, matchedDN, diagnosticMessage, and the
    optional [3] referral list."""
    body = _integer(0x0A, code) + _octets("") + _octets("")
    if referrals:
        body += _tlv(0xA3, b"".join(_octets(uri) for uri in referrals))
    return body


def bind_response(code: int = RESULT_SUCCESS, referrals: tuple[str, ...] = ()) -> bytes:
    return _tlv(0x61, _result(code, referrals))


def search_done(code: int = RESULT_SUCCESS, referrals: tuple[str, ...] = ()) -> bytes:
    return _tlv(0x65, _result(code, referrals))


def extended_response(code: int, referrals: tuple[str, ...] = ()) -> bytes:
    return _tlv(0x78, _result(code, referrals))


def search_entry(dn: str, attributes: dict[str, list[str]]) -> bytes:
    attrs = b"".join(
        _tlv(0x30, _octets(name) + _tlv(0x31, b"".join(_octets(v) for v in values)))
        for name, values in attributes.items()
    )
    return _tlv(0x64, _octets(dn) + _tlv(0x30, attrs))


def search_reference(*uris: str) -> bytes:
    return _tlv(0x73, b"".join(_octets(uri) for uri in uris))


def _message(message_id: int, op: bytes) -> bytes:
    return _tlv(0x30, _integer(0x02, message_id) + op)


# ---------------------------------------------------------------------------
# The scripted directory.
# ---------------------------------------------------------------------------


@dataclass
class Bind:
    host: str
    dn: str
    password: bytes


@dataclass
class Host:
    """What one host answers. Each field maps a request to the response ops."""

    # dn, password to the bindResponse op.
    bind: Callable[[str, bytes], bytes] = lambda _dn, _pw: bind_response()
    # base DN, scope to the ops of the answer: entries, references, then a done.
    search: Callable[[str, int], list[bytes]] = lambda _base, _scope: [search_done()]
    # The extendedResponse op for a StartTLS request.
    start_tls: Callable[[], bytes] = lambda: extended_response(RESULT_SUCCESS)


@dataclass
class WireDirectory:
    hosts: dict[str, Host] = field(default_factory=dict)
    # Every (host, port) a connection opened, in order, scripted or not.
    opened: list[tuple[str, int]] = field(default_factory=list)
    # Every bind, with the host it reached and the password it carried.
    binds: list[Bind] = field(default_factory=list)
    # Every request: (host, operation name).
    requests: list[tuple[str, str]] = field(default_factory=list)
    # Every ldap3 Connection that opened a socket, in order.
    connections: list = field(default_factory=list)

    def script(self, host: str = CONFIGURED_HOST) -> Host:
        return self.hosts.setdefault(host, Host())

    @property
    def opened_hosts(self) -> list[str]:
        return [host for host, _ in self.opened]

    def answer(self, host: str, data: bytes) -> list[bytes]:
        message_id, tag, fields = _read_request(data)
        name = _REQUEST_NAMES[tag]
        self.requests.append((host, name))
        responder = self.hosts[host]
        if name == "bindRequest":
            # version, name, [0] simple password
            dn, password = fields[1].decode(), fields[2]
            self.binds.append(Bind(host, dn, password))
            ops = [responder.bind(dn, password)]
        elif name == "searchRequest":
            # baseObject, scope, ...
            ops = responder.search(fields[0].decode(), int.from_bytes(fields[1], "big"))
        elif name == "extendedReq":
            ops = [responder.start_tls()]
        else:
            ops = []
        return [_message(message_id, op_bytes) for op_bytes in ops]


# The request operations these tests see, by their BER tag.
_REQUEST_NAMES = {
    0x60: "bindRequest",
    0x42: "unbindRequest",
    0x63: "searchRequest",
    0x77: "extendedReq",
    0x50: "abandonRequest",
}


def _read_tlv(data: bytes, start: int) -> tuple[int, bytes, int]:
    """(tag, value, the offset after it) of the BER element at start."""
    tag = data[start]
    first = data[start + 1]
    if first < 0x80:
        length, offset = first, start + 2
    else:
        count = first & 0x7F
        length = int.from_bytes(data[start + 2 : start + 2 + count], "big")
        offset = start + 2 + count
    return tag, data[offset : offset + length], offset + length


def _read_request(data: bytes) -> tuple[int, int, list[bytes]]:
    """The message id, the operation's tag, and the values of the operation's
    top-level fields, read from one BER-encoded LDAPMessage as ldap3 sent it.
    Only the fields the tests read are used; the rest of the request (a
    search's filter, its controls) is not decoded here."""
    _, message, _ = _read_tlv(data, 0)
    _, message_id, offset = _read_tlv(message, 0)
    tag, op, _ = _read_tlv(message, offset)
    fields: list[bytes] = []
    position = 0
    if tag & 0x20:  # constructed: a sequence of fields
        while position < len(op):
            _, value, position = _read_tlv(op, position)
            fields.append(value)
    return int.from_bytes(message_id, "big"), tag, fields


class WireSocket:
    """Stands in for the socket of one connection to one scripted host."""

    def __init__(self, directory: WireDirectory, host: str) -> None:
        self._directory = directory
        self._host = host
        self._pending = b""
        self.family = socket.AF_INET

    def sendall(self, data: bytes) -> None:
        self._pending += b"".join(self._directory.answer(self._host, data))

    def recv(self, size: int) -> bytes:
        chunk, self._pending = self._pending[:size], self._pending[size:]
        return chunk

    def settimeout(self, _timeout) -> None:
        pass

    def setsockopt(self, *_args) -> None:
        pass

    def shutdown(self, _how) -> None:
        pass

    def close(self) -> None:
        pass


def install(monkeypatch) -> WireDirectory:
    """Put the wire under every ldap3 connection for this test; returns it."""
    directory = WireDirectory()

    def candidate_addresses(self):
        return [
            [
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (self.host, self.port),
                None,
                None,
            ]
        ]

    def open_socket(self, address, use_ssl=False, unix_socket=False):
        host, port = address[4]
        directory.opened.append((host, port))
        if use_ssl or host not in directory.hosts:
            raise OSError("refused by the test wire")
        directory.connections.append(self.connection)
        self.connection.socket = WireSocket(directory, host)
        # What the real _open_socket does last: the connection is open.
        self.connection.closed = False

    monkeypatch.setattr(Server, "candidate_addresses", candidate_addresses)
    monkeypatch.setattr(BaseStrategy, "_open_socket", open_socket)
    return directory
