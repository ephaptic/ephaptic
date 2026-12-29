"""In-process stand-ins for sockets, Redis and the clock, shared by the test files."""

import asyncio
from contextlib import asynccontextmanager

import msgpack

from ephaptic.transports import Transport

# only a guard against a hanging test, nothing should ever get near it
TIMEOUT = 5


async def soon(awaitable):
    return await asyncio.wait_for(awaitable, TIMEOUT)


async def until(predicate):
    """Let the event loop run until `predicate()` holds."""
    async def poll():
        while not predicate(): await asyncio.sleep(0.001)
    await soon(poll())


async def settle():
    """Give already scheduled tasks a chance to run."""
    for _ in range(10): await asyncio.sleep(0)


class FakeTransport(Transport):
    """The server side of a connection. Frames are recorded as they would look to a client."""

    def __init__(self, remote_addr='10.0.0.1'):
        self.remote_addr = remote_addr
        self.sent = []
        self.closed = False
        self._incoming = asyncio.Queue()
        self._changed = asyncio.Event()

    async def send(self, data):
        if self.closed: raise Transport.ConnectionClosed
        assert isinstance(data, bytes)
        self.sent.append(msgpack.loads(data))
        self._changed.set()

    async def receive(self):
        item = await self._incoming.get()
        if isinstance(item, BaseException): raise item
        return item

    def feed(self, frame):
        self._incoming.put_nowait(msgpack.dumps(frame))

    def feed_raw(self, raw):
        self._incoming.put_nowait(raw)

    def close(self):
        self.closed = True
        self._incoming.put_nowait(Transport.ConnectionClosed())

    async def wait(self, predicate):
        """The first frame matching the predicate."""
        async def search():
            while True:
                for frame in self.sent:
                    if predicate(frame): return frame
                self._changed.clear()
                await self._changed.wait()
        return await soon(search())


class Peer:
    """A client which speaks raw frames to `handle_transport`."""

    def __init__(self, transport, task):
        self.transport = transport
        self.task = task
        self._id = 0

    def start(self, name, *args, **kwargs):
        self._id += 1
        self.transport.feed({'type': 'rpc', 'id': self._id, 'name': name, 'args': args, 'kwargs': kwargs})
        return self._id

    async def call(self, name, *args, **kwargs):
        """Returns the reply without its id."""
        call_id = self.start(name, *args, **kwargs)
        frame = await self.transport.wait(lambda f: f.get('id') == call_id)
        return {k: v for k, v in frame.items() if k != 'id'}

    async def stream(self, name, *args, **kwargs):
        """Returns every frame of a stream, without their ids."""
        call_id = self.start(name, *args, **kwargs)
        await self.transport.wait(lambda f: f.get('id') == call_id and ('done' in f or 'error' in f))
        return [{k: v for k, v in f.items() if k != 'id'} for f in self.transport.sent if f.get('id') == call_id]

    @property
    def events(self):
        return [frame for frame in self.transport.sent if frame.get('type') == 'event']

    async def hang_up(self):
        self.transport.close()
        await soon(self.task)


_NO_AUTH = object()


@asynccontextmanager
async def open_connection(ephaptic, auth=_NO_AUTH, init=True, transport=None):
    transport = transport or FakeTransport()
    if init: transport.feed({'type': 'init'} if auth is _NO_AUTH else {'type': 'init', 'auth': auth})
    peer = Peer(transport, asyncio.create_task(ephaptic.handle_transport(transport)))
    try:
        yield peer
    finally:
        if not peer.task.done(): await peer.hang_up()


class FakeClock:
    def __init__(self, now=1_000_000_000.0): # 20s before the end of a minute
        self.now = now

    def time(self):
        return self.now


class FakeBroker:
    """What several server processes connected to one Redis would share."""

    def __init__(self):
        self.urls = []
        self.subscribers = {}
        self.counters = {}
        self.expiries = {}

    def connect(self, url):
        self.urls.append(url)
        return FakeRedis(self)

    def deliver(self, channel, data):
        for queue in self.subscribers.get(channel, []):
            queue.put_nowait({'type': 'message', 'channel': channel.encode(), 'data': data})

    def drop_subscribers(self):
        for queue in self.subscribers.get('ephaptic:broadcast', []):
            queue.put_nowait(ConnectionError('Redis went away'))


class FakeRedis:
    def __init__(self, broker):
        self.broker = broker

    async def publish(self, channel, data):
        self.broker.deliver(channel, data)

    def pubsub(self):
        return FakePubSub(self.broker)

    def pipeline(self):
        return FakePipeline(self.broker)


class FakePubSub:
    def __init__(self, broker):
        self.broker = broker
        self.queue = asyncio.Queue()

    async def subscribe(self, channel):
        self.broker.subscribers.setdefault(channel, []).append(self.queue)
        self.queue.put_nowait({'type': 'subscribe', 'channel': channel.encode(), 'data': 1})

    async def listen(self):
        while True:
            item = await self.queue.get()
            if isinstance(item, Exception): raise item
            yield item

    async def aclose(self):
        for queues in self.broker.subscribers.values():
            if self.queue in queues: queues.remove(self.queue)


class FakePipeline:
    def __init__(self, broker):
        self.broker = broker
        self.commands = []

    def incr(self, key):
        self.commands.append(('incr', key))

    def expire(self, key, seconds):
        self.commands.append(('expire', key, seconds))

    async def execute(self):
        results = []
        for command, key, *rest in self.commands:
            if command == 'incr':
                self.broker.counters[key] = self.broker.counters.get(key, 0) + 1
                results.append(self.broker.counters[key])
            else:
                self.broker.expiries[key] = rest[0]
                results.append(True)
        return results
