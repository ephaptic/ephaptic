"""Transports, encodings, and the small helpers."""

import datetime
import types
import uuid

import pydantic
import pytest
from starlette.datastructures import Headers
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosedOK

import ephaptic
from ephaptic import Ephaptic, ServiceError
from ephaptic.decorators import META_KEY, Error, Event, Expose
from ephaptic.encodings import Encoding
from ephaptic.encodings.msgpack import MsgpackEncoding
from ephaptic.errors import EphapticError
from ephaptic.transports import Transport
from ephaptic.transports.fastapi_ws import FastAPIWebSocketTransport
from ephaptic.transports.websocket import StandaloneWebSocketTransport, WebSocketTransport
from ephaptic.utils import UnsupportedIdentityError, identity_key, parse_limit

from support import known_bug


# --- Encodings ------------------------------------------------------------------

def test_msgpack_round_trip():
    encoding = MsgpackEncoding()
    value = {'a': [1, 2.5, None, True, 'é'], 'b': b'\x00\xff'}
    assert encoding.decode(encoding.encode(value)) == value


def test_msgpack_sends_dates_and_uuids_as_strings():
    encoding = MsgpackEncoding()
    identifier = uuid.uuid4()
    moment = datetime.datetime(2025, 1, 2, tzinfo=datetime.timezone.utc)
    assert encoding.decode(encoding.encode([moment, moment.date(), identifier])) == [
        '2025-01-02T00:00:00+00:00', '2025-01-02', str(identifier),
    ]


def test_msgpack_refuses_unknown_types():
    with pytest.raises(TypeError, match="Cannot serialize type '<class 'object'>'"):
        MsgpackEncoding().encode(object())


async def test_the_base_classes_are_abstract():
    with pytest.raises(NotImplementedError): Encoding().encode(1)
    with pytest.raises(NotImplementedError): Encoding().decode(b'')
    with pytest.raises(NotImplementedError): await Transport().send(b'')
    with pytest.raises(NotImplementedError): await Transport().receive()


# --- Transports -----------------------------------------------------------------

class Socket:
    """Every flavour of socket at once; its operations fail with `error` if there is one."""

    def __init__(self, error=None, **attributes):
        self.error = error
        self.sent = []
        self.__dict__.update(attributes)

    async def _write(self, data):
        if self.error: raise self.error
        self.sent.append(data)

    async def _read(self):
        if self.error: raise self.error
        return b'incoming'

    send = send_bytes = _write
    receive = receive_bytes = recv = _read


CLOSED = ConnectionClosedOK(None, None)
CLIENT = types.SimpleNamespace(host='10.0.0.1')

@pytest.mark.parametrize('transport_type', [WebSocketTransport, StandaloneWebSocketTransport, FastAPIWebSocketTransport])
async def test_transports_pass_bytes_through(transport_type):
    socket = Socket(client=CLIENT)
    transport = transport_type(socket)
    await transport.send(b'outgoing')
    assert socket.sent == [b'outgoing']
    assert await transport.receive() == b'incoming'


@pytest.mark.parametrize('transport_type, error', [
    (WebSocketTransport, RuntimeError('closed')),
    (WebSocketTransport, ConnectionResetError()),
    (WebSocketTransport, Transport.ConnectionClosed()),
    (StandaloneWebSocketTransport, CLOSED),
    (FastAPIWebSocketTransport, WebSocketDisconnect(1000)),
    (FastAPIWebSocketTransport, RuntimeError('closed')),
])
async def test_sending_on_a_closed_connection(transport_type, error):
    transport = transport_type(Socket(error, client=CLIENT))
    for _ in range(2): # the second attempt shows that the send lock was released
        with pytest.raises(Transport.ConnectionClosed): await transport.send(b'x')


@pytest.mark.parametrize('transport_type, error', [
    (StandaloneWebSocketTransport, CLOSED),
    (FastAPIWebSocketTransport, WebSocketDisconnect(1000)),
    (FastAPIWebSocketTransport, RuntimeError('closed')),
])
async def test_receiving_on_a_closed_connection(transport_type, error):
    with pytest.raises(Transport.ConnectionClosed):
        await transport_type(Socket(error, client=CLIENT)).receive()


async def test_other_send_errors_are_not_mistaken_for_a_closed_connection():
    with pytest.raises(TypeError): await WebSocketTransport(Socket(TypeError('not bytes'))).send('x')


FORWARDED = Headers({'X-Real-IP': '9.9.9.9 , 10.0.0.2'})

@pytest.mark.parametrize('create, expected', [
    # Quart
    (lambda: WebSocketTransport(Socket(remote_addr='10.0.0.1', headers=FORWARDED)), '10.0.0.1'),
    (lambda: WebSocketTransport(Socket(remote_addr='10.0.0.1', headers=FORWARDED), 'X-Real-IP'), '9.9.9.9'),
    (lambda: WebSocketTransport(Socket(remote_addr='10.0.0.1', headers=FORWARDED), 'X-Missing'), '10.0.0.1'),
    (lambda: WebSocketTransport(Socket(remote_addr='10.0.0.1'), 'X-Real-IP'), '10.0.0.1'),
    (lambda: WebSocketTransport(Socket()), None),
    # websockets
    (lambda: StandaloneWebSocketTransport(Socket(remote_address=('10.0.0.1', 5))), '10.0.0.1'),
    (lambda: StandaloneWebSocketTransport(Socket(remote_address=('10.0.0.1', 5), request=types.SimpleNamespace(headers=FORWARDED)), 'X-Real-IP'), '9.9.9.9'),
    (lambda: StandaloneWebSocketTransport(Socket(remote_address=('10.0.0.1', 5), request=types.SimpleNamespace(headers=FORWARDED)), 'X-Missing'), '10.0.0.1'),
    (lambda: StandaloneWebSocketTransport(Socket(remote_address='/run/app.sock'), 'X-Real-IP'), None), # a unix socket
    # Starlette
    (lambda: FastAPIWebSocketTransport(Socket(client=CLIENT, headers=FORWARDED)), '10.0.0.1'),
    (lambda: FastAPIWebSocketTransport(Socket(client=CLIENT, headers=FORWARDED), 'X-Real-IP'), '9.9.9.9'),
    (lambda: FastAPIWebSocketTransport(Socket(client=CLIENT, headers=FORWARDED), 'X-Missing'), '10.0.0.1'),
    (lambda: FastAPIWebSocketTransport(Socket(client=None)), 'unknown'),
])
def test_the_remote_address(create, expected):
    assert create().remote_addr == expected


# --- Limits, identities and errors ------------------------------------------------

@pytest.mark.parametrize('limit, expected', [
    ('5/m', (5, 60)), ('5 / 2 hours', (5, 7200)), ('1 per day', (1, 86400)), ('3/10S', (3, 10)),
])
def test_parse_limit(limit, expected):
    assert parse_limit(limit) == expected


@pytest.mark.parametrize('limit, message', [
    (5, 'Invalid rate limit: 5'), ('5', 'expected a form like'), ('many/m', "count: 'many'"),
    ('5/', "period: ''"), ('5/-1m', "period: '-1m'"), ('5/fortnight', "unit: 'fortnight'"),
])
def test_parse_limit_explains_what_is_wrong(limit, message):
    with pytest.raises(ValueError, match=message): parse_limit(limit)


def test_identity_keys_keep_their_type():
    identifier = uuid.UUID(int=1)
    assert [identity_key(i) for i in ('1', 1, True, False, identifier)] == ['s:1', 'i:1', 'b:1', 'b:0', f'u:{identifier}']
    with pytest.raises(UnsupportedIdentityError, match="type 'tuple'"): identity_key(('org', 1))


def test_an_ephaptic_error_reads_well():
    assert str(EphapticError('CODE', 'message')) == '[CODE] message'
    assert str(EphapticError('CODE')) == 'CODE'


# --- Decorators -------------------------------------------------------------------

def test_events_can_be_registered_bare_called_or_renamed():
    registry = {}
    event = Event(registry)

    @event
    class Bare(pydantic.BaseModel): ...

    @event()
    class Called(pydantic.BaseModel): ...

    @event(name='renamed')
    class Named(pydantic.BaseModel): ...

    assert registry == {'Bare': Bare, 'Called': Called, 'renamed': Named}
    assert getattr(Named, META_KEY) == {'name': 'renamed'}


def test_errors_are_registered_under_their_code():
    registry = {}
    error = Error(registry)

    @error
    class ByCode(ServiceError): code = 'BY_CODE'

    @error(code='EXPLICIT')
    class Explicit(ServiceError): code = 'IGNORED'

    @error()
    class NoCode(Exception): ...

    assert registry == {'BY_CODE': ByCode, 'EXPLICIT': Explicit, 'NoCode': NoCode}


def test_an_unknown_option_names_the_valid_ones():
    with pytest.raises(TypeError, match=r'requires_logon.*Valid options are: .*requires_login'):
        Expose({})(requires_logon=True)


@known_bug('the parsed limit replaces the original in the shared options, and is then parsed again', raises=ValueError)
def test_a_configured_expose_decorator_can_be_reused():
    eph = Ephaptic()
    limited = eph.expose(rate_limit='5/m')

    @limited
    def first(): ...

    @limited
    def second(): ...

    assert getattr(first, META_KEY)['rate_limit'] == getattr(second, META_KEY)['rate_limit'] == (5, 60)


# --- The package --------------------------------------------------------------------

def test_the_router_is_available_from_the_package():
    from ephaptic.ext.fastapi import Router
    assert ephaptic.Router is Router
    with pytest.raises(AttributeError, match="'ephaptic' has no attribute 'Nope'"): ephaptic.Nope
