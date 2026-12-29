import asyncio
import gc
import threading

import msgpack
import pytest
import websockets

from ephaptic import connect
from ephaptic.client import client as client_module
from ephaptic.client.client import EphapticClient
from ephaptic.client.queue import AsyncQueue
from ephaptic.errors import EphapticError

from support import known_bug, settle, soon, until


class Socket:
    def __init__(self):
        self.sent = []
        self.send_error = None
        self.close_error = None
        self.closed = False
        self._incoming = asyncio.Queue()

    async def send(self, data):
        if self.send_error: raise self.send_error
        self.sent.append(msgpack.loads(data))

    async def close(self):
        self.closed = True
        if self.close_error: raise self.close_error

    def __aiter__(self): return self

    async def __anext__(self):
        item = await self._incoming.get()
        if isinstance(item, BaseException): raise item
        return item

    def feed(self, frame): self._incoming.put_nowait(msgpack.dumps(frame))

    def feed_raw(self, raw): self._incoming.put_nowait(raw)

    def drop(self, error=None): self._incoming.put_nowait(error or StopAsyncIteration())


class Network:
    """Replaces `websockets.connect`, and the pauses between reconnection attempts."""

    def __init__(self):
        self.sockets = []
        self.urls = []
        self.failures = [] # one per upcoming attempt; None lets it through
        self.delays = []
        self.resume = asyncio.Event()
        self.prepare = lambda socket: None

    async def connect(self, url):
        self.urls.append(url)
        failure = self.failures.pop(0) if self.failures else None
        if failure: raise failure
        socket = Socket()
        self.prepare(socket)
        self.sockets.append(socket)
        return socket

    async def sleep(self, delay):
        self.delays.append(delay)
        await self.resume.wait()


@pytest.fixture
async def network(monkeypatch):
    net = Network()

    class Asyncio:
        """`asyncio`, except for `sleep`."""
        sleep = staticmethod(net.sleep)
        def __getattr__(self, name): return getattr(asyncio, name)

    monkeypatch.setattr(websockets, 'connect', net.connect)
    monkeypatch.setattr(client_module, 'asyncio', Asyncio())
    monkeypatch.setattr(client_module.random, 'random', lambda: 0.5)
    return net


@pytest.fixture
async def client(network):
    instance = await connect('ws://server/_ephaptic')
    yield instance
    await instance.disconnect()


@pytest.fixture
def socket(client, network):
    return network.sockets[0]


async def start(client, socket, name, *args, **kwargs):
    """Starts a call, and returns it once its frame was sent."""
    count = len(socket.sent)
    task = asyncio.create_task(client.call(name, *args, **kwargs))
    await until(lambda: len(socket.sent) > count or task.done())
    return task


async def open_stream(client, socket, name='stream'):
    task = await start(client, socket, name)
    call_id = socket.sent[-1]['id']
    socket.feed({'id': call_id, 'stream': True})
    return call_id, await soon(task)


async def collect(stream):
    return [chunk async for chunk in stream]


async def failure(awaitable):
    with pytest.raises(EphapticError) as caught: await soon(awaitable)
    return caught.value


# --- Connecting -------------------------------------------------------------------

@pytest.mark.parametrize('url, expected', [
    ('http://host/x', 'ws://host/x'), ('HTTPS://host/http://x', 'wss://host/http://x'), ('wss://host', 'wss://host'), (None, None),
])
def test_urls_are_normalised(url, expected):
    assert EphapticClient(url).url == expected


async def test_connecting_sends_the_init_frame_and_reports_each_state(network):
    states = []
    client = EphapticClient('http://server', auth={'token': 't'})
    def broken(state): raise RuntimeError('listener')
    client.on_state_change(broken)
    assert client.on_state_change(states.append) == states.append
    assert client.state == 'disconnected'

    await client.connect()
    await client.connect() # already connected, so there is nothing to do
    assert network.urls == ['ws://server']
    assert network.sockets[0].sent == [{'type': 'init', 'auth': {'token': 't'}}]
    assert (client.state, states) == ('connected', ['connecting', 'connected'])

    client.off_state_change(states.append)
    await client.disconnect()
    assert (client.state, states) == ('closed', ['connecting', 'connected'])
    assert network.sockets[0].closed


@pytest.mark.parametrize('options, frame', [
    ({}, {'type': 'init'}), ({'auth': None}, {'type': 'init', 'auth': None}), ({'auth': ''}, {'type': 'init', 'auth': ''}),
])
async def test_auth_is_sent_whenever_it_was_given(network, options, frame):
    client = await connect('ws://server', **options)
    assert network.sockets[0].sent == [frame]
    await client.disconnect()


async def test_simultaneous_first_calls_share_one_connection(network):
    client = EphapticClient('ws://server')
    calls = [asyncio.create_task(client.call('a')), asyncio.create_task(client.call('b'))]
    await until(lambda: network.sockets and len(network.sockets[0].sent) == 3)
    [socket] = network.sockets
    assert [(f['type'], f.get('id')) for f in socket.sent] == [('init', None), ('rpc', 1), ('rpc', 2)]
    for frame in socket.sent[1:]: socket.feed({'id': frame['id'], 'result': frame['name']})
    assert await soon(asyncio.gather(*calls)) == ['a', 'b']
    await client.disconnect()


async def test_a_failed_connection_is_a_typed_error(network):
    network.failures = [OSError('refused')]
    client = EphapticClient('ws://server')
    error = await failure(client.connect())
    assert (error.code, error.message) == ('CONNECT_FAILED', 'Could not connect to ws://server: refused')
    assert client.state == 'disconnected'


async def test_a_failed_handshake_is_a_typed_error(network):
    def prepare(socket): socket.send_error = OSError('gone')
    network.prepare = prepare
    client = EphapticClient('ws://server')
    assert (await failure(client.connect())).code == 'CONNECT_FAILED'
    assert client.state == 'disconnected' and client.ws is None


@known_bug('when the init frame cannot be sent the socket is forgotten without being closed, so it leaks')
async def test_a_failed_handshake_closes_the_socket(network):
    client = EphapticClient('ws://server', auth=object()) # cannot be encoded
    assert (await failure(client.connect())).code == 'CONNECT_FAILED'
    assert network.sockets[0].closed


# --- Calls --------------------------------------------------------------------------

async def test_a_call_sends_its_arguments_and_returns_the_result(client, socket):
    task = await start(client, socket, 'add', 1, b=2)
    assert socket.sent[-1] == {'type': 'rpc', 'id': 1, 'name': 'add', 'args': [1], 'kwargs': {'b': 2}}
    socket.feed({'id': 1, 'result': None})
    assert await soon(task) is None

    task = asyncio.create_task(client.any_name('x'))
    await until(lambda: len(socket.sent) == 3)
    assert (socket.sent[-1]['id'], socket.sent[-1]['name']) == (2, 'any_name')
    socket.feed({'id': 2, 'result': 'y'})
    assert await soon(task) == 'y'


def test_private_names_are_not_remote_functions():
    with pytest.raises(AttributeError, match='_secret'): EphapticClient('ws://server')._secret


async def test_replies_are_matched_by_id(client, socket):
    first, second = await start(client, socket, 'a'), await start(client, socket, 'b')
    socket.feed({'id': 2, 'error': {'code': 'NOPE', 'message': 'no', 'data': [1]}})
    socket.feed({'id': 1, 'result': 'first'})
    assert await soon(first) == 'first'
    error = await failure(second)
    assert (error.code, error.message, error.data) == ('NOPE', 'no', [1])


async def test_a_call_times_out_and_its_late_reply_is_ignored(client, socket):
    client.timeout = 0.01
    error = await failure(client.slow())
    assert (error.code, error.message) == ('TIMEOUT', 'slow timed out; exceeded 0.01s.')
    client.timeout = 5
    socket.feed({'id': 1, 'result': 'late'})
    socket.feed({'id': 1, 'stream': True})
    task = await start(client, socket, 'next')
    socket.feed({'id': 2, 'result': 'ok'})
    assert await soon(task) == 'ok'


async def test_the_timeout_can_be_disabled(client, socket):
    client.timeout = None
    task = await start(client, socket, 'slow')
    socket.feed({'id': 1, 'result': 'ok'})
    assert await soon(task) == 'ok'


async def test_cancelling_a_call_releases_it(client, socket):
    task = await start(client, socket, 'slow')
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert client._pending_calls == {}


async def test_cancelling_a_call_without_a_timeout_ignores_its_reply(client, socket):
    client.timeout = None
    for reply in ({'result': 1}, {'stream': True}):
        task = await start(client, socket, 'slow')
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        socket.feed({'id': socket.sent[-1]['id'], **reply})
    task = await start(client, socket, 'next')
    socket.feed({'id': 3, 'result': 'ok'})
    assert await soon(task) == 'ok'
    assert client._pending_calls == {} and not client._pending_streams


@known_bug('with timeout=None, a cancelled call stays registered until the server replies')
async def test_cancelling_a_call_without_a_timeout_releases_it(client, socket):
    client.timeout = None
    task = await start(client, socket, 'slow')
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    assert client._pending_calls == {}


async def test_arguments_which_cannot_be_encoded(client, socket):
    error = await failure(client.save(object()))
    assert error.code == 'ENCODE_ERROR' and "'save'" in error.message
    assert len(socket.sent) == 1 and client._pending_calls == {}


async def test_a_call_which_cannot_be_sent(client, socket):
    socket.send_error = OSError('broken pipe')
    error = await failure(client.save())
    assert error.code == 'DISCONNECTED' and "'save'" in error.message
    assert client._pending_calls == {}


async def test_calling_after_a_disconnect_is_refused(client, socket, network):
    socket.close_error = OSError('already closed')
    await client.disconnect()
    assert (await failure(client.echo())).code == 'DISCONNECTED'
    assert len(network.sockets) == 1


# --- Malformed frames -----------------------------------------------------------------

async def test_malformed_frames_do_not_end_the_connection(client, socket, caplog):
    task = await start(client, socket, 'echo')
    socket.feed_raw(b'\xc1')
    for frame in ('text', {'no': 'id'}, {'type': 'event', 'name': 'e', 'payload': 'text'}, {'id': 99, 'result': 1}, {'id': 99, 'chunk': 1}, {'id': 99, 'done': True}):
        socket.feed(frame)
    socket.feed({'id': 1, 'result': 'ok'})
    assert await soon(task) == 'ok'
    assert client.state == 'connected'
    assert 'undecodable' in caplog.text and 'structurally invalid' in caplog.text


async def test_a_reply_without_a_result_is_a_protocol_error(client, socket):
    task = await start(client, socket, 'echo')
    socket.feed({'id': 1})
    assert (await failure(task)).code == 'PROTOCOL_ERROR'


async def test_a_frame_which_cannot_be_interpreted_fails_whatever_it_belongs_to(client, socket, monkeypatch):
    call = await start(client, socket, 'echo')
    stream_id, stream = await open_stream(client, socket)
    # there is no frame which is known to break the dispatcher and also has an id
    def broken(data): raise ValueError('confusing')
    monkeypatch.setattr(client, '_dispatch_frame', broken)
    for frame in ('text', {'id': 1}, {'id': stream_id}, {'id': 99}): socket.feed(frame)
    assert (await failure(call)).code == 'PROTOCOL_ERROR'
    assert (await failure(collect(stream))).code == 'PROTOCOL_ERROR'
    assert client._pending_calls == {} and not client._pending_streams


# --- Streams --------------------------------------------------------------------------

async def test_a_stream_yields_its_chunks(client, socket):
    call_id, stream = await open_stream(client, socket)
    for chunk in (0, None, 'x'): socket.feed({'id': call_id, 'chunk': chunk})
    socket.feed({'id': call_id, 'done': True})
    assert await soon(collect(stream)) == [0, None, 'x']
    assert not client._pending_streams


async def test_an_error_ends_a_stream_after_the_chunks_before_it(client, socket):
    call_id, stream = await open_stream(client, socket)
    socket.feed({'id': call_id, 'chunk': 1})
    socket.feed({'id': call_id, 'error': {'code': 'BROKEN', 'message': 'm'}})
    assert await soon(stream.__anext__()) == 1
    assert (await failure(stream.__anext__())).code == 'BROKEN'


async def test_an_abandoned_stream_is_released(client, socket):
    call_id, stream = await open_stream(client, socket)
    socket.feed({'id': call_id, 'chunk': 1})
    async for _ in stream: break
    await stream.aclose()
    assert not client._pending_streams

    call_id, stream = await open_stream(client, socket)
    del stream # never iterated at all
    await settle() # until the event loop lets go of the finished call as well
    gc.collect()
    assert not client._pending_streams


@known_bug("ids restart with each connection, and an old stream releases its id even if that now belongs to a new connection's stream, which then waits forever")
async def test_an_old_stream_does_not_release_a_stream_of_the_next_connection(client, socket, network):
    old_id, old = await open_stream(client, socket)
    network.resume.set()
    socket.drop()
    await until(lambda: len(network.sockets) == 2 and client.state == 'connected')

    new_id, new = await open_stream(client, network.sockets[1])
    if (old_id, new_id) != (1, 1): raise RuntimeError('the scenario needs two streams with the same id')
    try: await soon(collect(old))
    except EphapticError: ...
    assert new_id in client._pending_streams


async def test_the_queue_drops_everything_after_its_end():
    queue = AsyncQueue()
    queue.push(1)
    queue.close()
    queue.push(2)
    queue.close()
    queue.throw(ValueError())
    assert await soon(collect(queue)) == [1]

    failed = AsyncQueue()
    failed.throw(ValueError('first'))
    failed.throw(ValueError('second'))
    with pytest.raises(ValueError, match='first'): await soon(collect(failed))


async def test_abandoning_a_queue_reports_it_once_and_survives_a_broken_callback():
    calls = []
    def abandoned():
        calls.append(1)
        raise RuntimeError()

    queue = AsyncQueue()
    queue.on_abandon = abandoned
    await queue.aclose() # before it was ever iterated
    await queue.aclose()
    queue.push(1)
    assert calls == [1] and queue._queue.empty()


# --- Losing the connection --------------------------------------------------------------

async def test_losing_the_connection_fails_pending_work_and_reconnects(client, socket, network):
    states = []
    client.on_state_change(states.append)
    call = await start(client, socket, 'echo')
    _, stream = await open_stream(client, socket)

    network.failures = [OSError('still down'), None]
    socket.drop(OSError('reset'))
    assert (await failure(call)).code == 'DISCONNECTED'
    assert (await failure(collect(stream))).code == 'DISCONNECTED'
    await until(lambda: network.delays == [1.5])
    assert client.state == 'reconnecting'

    network.resume.set()
    await until(lambda: client.state == 'connected')
    assert network.delays == [1.5, 2.5] # twice as long after each failure, plus jitter
    assert network.sockets[1].sent == [{'type': 'init'}]
    assert states == ['reconnecting', 'disconnected', 'reconnecting', 'connected']

    # ids and the backoff both start over
    call = await start(client, network.sockets[1], 'echo')
    assert network.sockets[1].sent[-1]['id'] == 1
    network.resume.clear()
    network.sockets[1].drop()
    assert (await failure(call)).code == 'DISCONNECTED'
    await until(lambda: len(network.delays) == 3)
    assert network.delays[-1] == 1.5


async def test_the_backoff_is_capped(client, socket, network):
    client._retry_count = 20
    socket.drop()
    await until(lambda: network.delays)
    assert network.delays == [30.5]


async def test_disconnecting_fails_pending_work(client, socket):
    call = await start(client, socket, 'echo')
    _, stream = await open_stream(client, socket)
    await client.disconnect()
    assert (await failure(call)).code == 'DISCONNECTED'
    assert (await failure(collect(stream))).code == 'DISCONNECTED'
    assert client.state == 'closed'


async def test_disconnecting_stops_a_pending_reconnect(client, socket, network):
    socket.drop()
    await until(lambda: network.delays)
    await client.disconnect()
    network.resume.set()
    await settle()
    assert client.state == 'closed' and len(network.sockets) == 1


async def test_disconnecting_during_a_reconnect_attempt_stops_the_retries(client, socket, network, monkeypatch):
    async def refuse(url):
        await client.disconnect() # cannot cancel the attempt, since that is the current task
        raise OSError('refused')

    socket.drop()
    await until(lambda: network.delays)
    monkeypatch.setattr(websockets, 'connect', refuse)
    network.resume.set()
    await until(lambda: client._closed)
    await settle()
    assert len(network.delays) == 1


async def test_a_reconnect_notices_that_the_client_was_closed(client, socket, network, monkeypatch):
    async def close_meanwhile(delay): client._closed = True
    monkeypatch.setattr(type(client_module.asyncio), 'sleep', staticmethod(close_meanwhile))
    socket.drop()
    await until(lambda: client.state == 'closed')
    assert len(network.sockets) == 1

    await client._schedule_reconnect()
    assert client.state == 'closed' and len(network.sockets) == 1


async def test_a_cancelled_listener_or_reconnect_leaves_the_client_disconnected(client, socket, network):
    # cancelled from outside, e.g. by a framework which is shutting down, rather than by disconnect()
    socket.drop()
    await until(lambda: network.delays)
    client._reconnect_task.cancel()
    await until(lambda: client._reconnect_task.done())
    assert client.state == 'disconnected'

    await client.connect()
    await settle()
    client._listen_task.cancel()
    await until(lambda: client._listen_task.done())
    assert client.state == 'disconnected' and client.ws is None
    assert len(network.delays) == 1


# --- Events -----------------------------------------------------------------------------

def event(name, *args, **kwargs):
    return {'type': 'event', 'name': name, 'payload': {'args': list(args), 'kwargs': kwargs}}


async def test_events_reach_every_handler_even_if_one_raises(client, socket):
    received = []

    @client.on('news')
    def broken(*args, **kwargs): raise RuntimeError('handler')

    @client.on('news')
    async def asynchronous(*args, **kwargs): received.append(('async', args, kwargs))

    client.on('news', lambda *args, **kwargs: received.append(('sync', args, kwargs)))
    socket.feed(event('news', 1, a=2))
    socket.feed(event('something else'))
    await until(lambda: len(received) == 2)
    assert sorted(received) == [('async', (1,), {'a': 2}), ('sync', (1,), {'a': 2})]

    received.clear()
    socket.feed({'type': 'event', 'name': 'news'}) # no payload
    await until(lambda: len(received) == 2)
    assert sorted(received) == [('async', (), {}), ('sync', (), {})]


async def dispatch(client, *frames):
    for frame in frames: client._dispatch_frame(frame)
    await settle()


async def test_off_removes_only_the_given_handler():
    client, received = EphapticClient('ws://server'), []
    first, second = lambda: received.append(1), lambda: received.append(2)
    client.on('news', first)
    client.on('news', second)
    client.off('news', first)
    client.off('unknown', first)
    await dispatch(client, event('news'))
    assert received == [2]
    client.off('news', second)
    await dispatch(client, event('news'))
    assert received == [2] and client._event_handlers == {}


async def test_once_runs_a_handler_a_single_time():
    client, received = EphapticClient('ws://server'), []

    @client.once('news')
    def handler(value): received.append(value)

    client.on('news', lambda value: received.append('always'))
    await dispatch(client, event('news', 1), event('news', 2)) # back to back, before any handler ran
    assert sorted(received, key=str) == [1, 'always', 'always']

    client.once('other', handler)
    client.off('other', handler)
    await dispatch(client, event('other', 3))
    assert 3 not in received

    client.once('last', handler)
    await dispatch(client, event('last', 4))
    assert received[-1] == 4
    assert list(client._event_handlers) == ['news']
    assert client._once_wrappers == {} and client._once_by_wrapper == {}


@known_bug('registering a handler twice with once() forgets the first registration, so off() only removes the second')
async def test_off_removes_every_once_registration():
    client, received = EphapticClient('ws://server'), []
    handler = lambda: received.append(1)
    client.once('news', handler)
    client.once('news', handler)
    client.off('news', handler)
    await dispatch(client, event('news'))
    assert received == []


async def test_the_async_helper_moves_blocking_functions_to_a_thread():
    client = EphapticClient('ws://server')
    async def coroutine(): return threading.get_ident()
    assert await client._async(coroutine)() == threading.get_ident()
    assert await client._async(threading.get_ident)() != threading.get_ident()
