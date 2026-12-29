import asyncio

import msgpack
import pytest

pytest.importorskip('quart')
from quart import Quart
from quart.testing.connections import WebsocketResponseError

from ephaptic import Ephaptic, active_user
from ephaptic.ephaptic import CHANNEL_NAME

from support import soon, until


@pytest.fixture
def app():
    return Quart(__name__)


async def rpc(ws, name, call_id=1):
    await ws.send(msgpack.dumps({'type': 'rpc', 'id': call_id, 'name': name}))
    return msgpack.loads(await soon(ws.receive()))


async def test_calls_and_events_over_the_websocket(app):
    eph = Ephaptic.from_app(app)
    eph.identity_loader(lambda auth: auth)
    eph.expose_all({'whoami': lambda: active_user()})

    async with app.test_client().websocket('/_ephaptic') as ws:
        await ws.send(msgpack.dumps({'type': 'init', 'auth': 'alice'}))
        assert await rpc(ws, 'whoami') == {'id': 1, 'result': 'alice'}
        await eph.to('alice').ping(1)
        assert msgpack.loads(await soon(ws.receive())) == {
            'type': 'event', 'name': 'ping', 'payload': {'args': [1], 'kwargs': {}},
        }
        assert list(eph.manager.active) == ['s:alice']
    await until(lambda: not eph.manager.active)


async def test_simultaneous_connections_keep_their_own_socket(app):
    eph = Ephaptic.from_app(app, path='/ws')
    eph.identity_loader(lambda auth: auth)
    eph.expose_all({'whoami': lambda: active_user()})

    client = app.test_client()
    async with client.websocket('/ws') as alice, client.websocket('/ws') as bob:
        await alice.send(msgpack.dumps({'type': 'init', 'auth': 'alice'}))
        await bob.send(msgpack.dumps({'type': 'init', 'auth': 'bob'}))
        assert await asyncio.gather(rpc(alice, 'whoami'), rpc(bob, 'whoami')) == [
            {'id': 1, 'result': 'alice'}, {'id': 1, 'result': 'bob'},
        ]


async def test_allowed_origins(app):
    eph = Ephaptic.from_app(app, allowed_origins=['https://good.example'])
    eph.expose_all({'ping': lambda: 'pong'})
    client = app.test_client()

    async with client.websocket('/_ephaptic', headers={'Origin': 'https://good.example'}) as ws:
        assert await rpc(ws, 'ping') == {'id': 1, 'result': 'pong'}

    for headers in ({'Origin': 'https://evil.example'}, {}):
        with pytest.raises(WebsocketResponseError) as caught:
            async with client.websocket('/_ephaptic', headers=headers) as ws: await soon(ws.receive())
        assert caught.value.response.status_code == 403


async def test_the_ip_header_separates_callers_behind_a_proxy(app, clock):
    eph = Ephaptic.from_app(app, ip_header='X-Forwarded-For')
    eph.expose(name='limited', rate_limit='1/m')(lambda: 'ok')

    async def attempt(address):
        async with app.test_client().websocket('/_ephaptic', headers={'X-Forwarded-For': address}) as ws:
            reply = await rpc(ws, 'limited')
            return reply.get('result') or reply['error']['code']

    assert [await attempt(a) for a in ('1.1.1.1', '1.1.1.1, 10.0.0.1', '2.2.2.2')] == ['ok', 'RATELIMIT', 'ok']


async def test_the_redis_listener_starts_with_the_app(app, redis_broker):
    app.config['BACKGROUND_TASK_SHUTDOWN_TIMEOUT'] = 0 # Quart waits this long before it cancels the listener
    eph = Ephaptic.from_app(app, redis_url='redis://cache/1')
    eph.identity_loader(lambda auth: auth)
    assert redis_broker.urls == ['redis://cache/1']

    async with app.test_app() as running:
        await until(lambda: redis_broker.subscribers.get(CHANNEL_NAME))
        async with running.test_client().websocket('/_ephaptic') as ws:
            await ws.send(msgpack.dumps({'type': 'init', 'auth': 'alice'}))
            await until(lambda: eph.manager.active)
            await eph.to('alice').ping()
            assert msgpack.loads(await soon(ws.receive()))['name'] == 'ping'
