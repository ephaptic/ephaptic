import threading
import typing
from contextlib import asynccontextmanager

import msgpack
import pydantic
import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import ephaptic as package
from ephaptic import Ephaptic, Router, ServiceError, active_user, is_http, is_rpc
from ephaptic.ephaptic import CHANNEL_NAME
from ephaptic.utils import UnsupportedIdentityError

from support import known_bug, open_connection, until


@pytest.fixture
def app():
    return FastAPI()


@pytest.fixture
def eph(app):
    instance = Ephaptic.from_app(app)
    instance.identity_loader(lambda auth: auth)
    instance.http_identity_loader(lambda request: request.headers.get('X-User'))
    return instance


@pytest.fixture
def client(app):
    return TestClient(app)


# --- The WebSocket endpoint -------------------------------------------------------

def rpc(ws, name, *args, call_id=1):
    ws.send_bytes(msgpack.dumps({'type': 'rpc', 'id': call_id, 'name': name, 'args': args}))
    return msgpack.loads(ws.receive_bytes())


def test_calls_over_the_websocket(eph, client):
    eph.expose_all({'whoami': lambda: active_user()})
    with client.websocket_connect('/_ephaptic') as ws:
        ws.send_bytes(msgpack.dumps({'type': 'init', 'auth': 'alice'}))
        assert rpc(ws, 'whoami', call_id=7) == {'id': 7, 'result': 'alice'}
        assert list(eph.manager.active) == ['s:alice']
    assert eph.manager.active == {}


def test_a_custom_path_and_allowed_origins(app, client):
    eph = Ephaptic.from_app(app, path='/ws', allowed_origins=['https://good.example'])
    eph.expose_all({'ping': lambda: 'pong'})

    with client.websocket_connect('/ws', headers={'Origin': 'https://good.example'}) as ws:
        assert rpc(ws, 'ping') == {'id': 1, 'result': 'pong'}

    for headers in ({'Origin': 'https://evil.example'}, {}):
        with pytest.raises(WebSocketDisconnect) as caught:
            with client.websocket_connect('/ws', headers=headers): ...
        assert caught.value.code == 1008


def test_the_ip_header_separates_callers_behind_a_proxy(app, client, clock):
    eph = Ephaptic.from_app(app, ip_header='X-Forwarded-For')
    eph.expose(name='limited', rate_limit='1/m')(lambda: 'ok')

    def attempt(address):
        with client.websocket_connect('/_ephaptic', headers={'X-Forwarded-For': address}) as ws:
            reply = rpc(ws, 'limited')
            return reply.get('result') or reply['error']['code']

    assert [attempt('1.1.1.1'), attempt('1.1.1.1, 10.0.0.1'), attempt('2.2.2.2')] == ['ok', 'RATELIMIT', 'ok']


# --- HTTP ---------------------------------------------------------------------------

def test_the_http_context(eph, app, client):
    @app.get('/plain')
    def plain(): return [active_user(), is_http(), is_rpc()]

    assert client.get('/plain').json() == [None, True, False]
    assert client.get('/plain', headers={'X-User': 'alice'}).json() == ['alice', True, False]
    assert client.get('/plain').json() == [None, True, False]
    assert active_user() is None and not is_http()

    @eph.http_identity_loader
    async def load(request: Request): return 'async ' + request.headers['X-User']
    assert client.get('/plain', headers={'X-User': 'bob'}).json() == ['async bob', True, False]


def test_without_an_http_identity_loader_requests_are_anonymous(app, client):
    Ephaptic.from_app(app)

    @app.get('/plain')
    def plain(): return active_user()

    assert client.get('/plain', headers={'X-User': 'alice'}).json() is None


def test_a_service_error_becomes_an_http_response(eph, app, client):
    @app.get('/broke')
    def broke(): raise ServiceError('Pay up.', code='BROKE', status_code=402, data={'missing': 5})

    @app.get('/later')
    def later(): raise ServiceError('Later.', data={'retry_after': 9})

    response = client.get('/broke')
    assert (response.status_code, response.json()) == (402, {'code': 'BROKE', 'message': 'Pay up.', 'data': {'missing': 5}})
    assert 'Retry-After' not in response.headers
    assert client.get('/later').headers['Retry-After'] == '9'


@known_bug('an exception from the HTTP identity loader fails every request with a 500; over RPC, and in the TypeScript server, the caller becomes anonymous', raises=ValueError)
def test_an_http_identity_loader_which_raises_leaves_the_request_anonymous(eph, client):
    router = eph.router()
    router.get('/whoami')(lambda: active_user())
    eph.include(router)

    @eph.http_identity_loader
    def load(request): raise ValueError('bad token')
    assert client.get('/whoami').json() is None


@known_bug('an unusable HTTP identity fails with a 500 on rate limited routes; over RPC, and in the TypeScript server, the caller becomes anonymous', raises=UnsupportedIdentityError)
def test_an_unusable_http_identity_leaves_the_request_anonymous(eph, client):
    router = eph.router()
    router.get('/limited', limit='5/m', name='limited')(lambda: 'ok')
    eph.include(router)
    eph.http_identity_loader(lambda request: {'id': 1})
    assert client.get('/limited').status_code == 200


# --- Redis ----------------------------------------------------------------------------

@pytest.mark.parametrize('user_lifespan', [True, False])
async def test_the_redis_listener_starts_with_the_app(redis_broker, user_lifespan):
    log = []

    @asynccontextmanager
    async def lifespan(app):
        log.append('startup')
        yield {'pool': 'db'}
        log.append('shutdown')

    app = FastAPI(lifespan=lifespan)
    if not user_lifespan: app.router.lifespan_context = None

    eph = Ephaptic.from_app(app, redis_url='redis://cache/1')
    eph.identity_loader(lambda auth: auth)
    assert redis_broker.urls == ['redis://cache/1']
    assert redis_broker.subscribers == {}

    async with app.router.lifespan_context(app) as state:
        assert state == ({'pool': 'db'} if user_lifespan else None)
        await until(lambda: redis_broker.subscribers.get(CHANNEL_NAME))
        async with open_connection(eph, auth='alice') as alice:
            await until(lambda: eph.manager.active)
            await eph.to('alice').ping()
            assert (await alice.transport.wait(lambda f: True))['name'] == 'ping'
    assert log == (['startup', 'shutdown'] if user_lifespan else [])


# --- Router -----------------------------------------------------------------------------

@pytest.fixture
def router(eph):
    return eph.router()


async def call(eph, name, *args, auth=None, **kwargs):
    async with open_connection(eph, auth=auth) as peer:
        return await peer.call(name, *args, **kwargs)


async def test_every_verb_serves_both_http_and_rpc(eph, client, router):
    for verb in ('get', 'post', 'put', 'delete', 'patch'):
        getattr(router, verb)('/thing', name=f'{verb}_thing')(lambda verb=verb: [verb, is_http(), is_rpc()])
    eph.include(router)

    for verb in ('get', 'post', 'put', 'delete', 'patch'):
        assert client.request(verb.upper(), '/thing').json() == [verb, True, False]
        assert await call(eph, f'{verb}_thing') == {'result': [verb, False, True]}


async def test_a_login_is_required_on_both_sides(eph, client, router):
    @router.get('/secret', requires_login=True)
    async def secret() -> str: return active_user()
    eph.include(router)

    response = client.get('/secret')
    assert (response.status_code, response.json()) == (401, {'code': 'UNAUTHORIZED', 'message': 'Unauthorized', 'data': None})
    assert client.get('/secret', headers={'X-User': 'alice'}).json() == 'alice'
    assert (await call(eph, 'secret'))['error']['code'] == 'UNAUTHORIZED'
    assert await call(eph, 'secret', auth='alice') == {'result': 'alice'}

    # whoever reaches the registered function without going through dispatch is still checked
    with pytest.raises(ServiceError) as caught: await eph._exposed_functions['secret']()
    assert caught.value.code == 'UNAUTHORIZED'


async def test_a_user_shares_one_rate_limit_between_http_and_rpc(eph, client, router, clock):
    router.get('/limited', limit='2/m')(lambda: 'ok')
    eph.include(router)

    assert client.get('/limited', headers={'X-User': 'alice'}).status_code == 200
    assert await call(eph, 'limited', auth='alice') == {'result': 'ok'}
    response = client.get('/limited', headers={'X-User': 'alice'})
    assert (response.status_code, response.json()['code']) == (429, 'RATELIMIT')
    assert response.headers['Retry-After'] == '20'
    assert client.get('/limited', headers={'X-User': 'bob'}).status_code == 200


def test_http_rate_limits_fall_back_to_the_peer_address(app, clock):
    eph = Ephaptic.from_app(app, ip_header='X-Forwarded-For')
    router = eph.router()
    router.get('/limited', limit='1/m')(lambda: 'ok')
    eph.include(router)

    statuses = [
        TestClient(app, client=(address, 1)).get('/limited', headers=headers).status_code
        for address, headers in [('1.1.1.1', {}), ('1.1.1.1', {}), ('2.2.2.2', {}), ('1.1.1.1', {'X-Forwarded-For': '3.3.3.3'})]
    ]
    assert statuses == [200, 429, 200, 200]


async def test_generators_stream_on_both_sides(eph, client, router):
    closed = []

    @router.get('/asynchronous')
    async def asynchronous() -> typing.AsyncGenerator[int, None]:
        for n in range(2): yield n

    @router.get('/synchronous')
    def synchronous() -> typing.Generator[int, None, None]:
        try:
            for n in range(2): yield n
        finally: closed.append(1)

    eph.include(router)
    for name in ('asynchronous', 'synchronous'):
        response = client.get(f'/{name}')
        assert response.headers['content-type'] == 'application/jsonl'
        assert response.text.split() == ['0', '1']
        async with open_connection(eph) as peer:
            assert await peer.stream(name) == [{'stream': True}, {'chunk': 0}, {'chunk': 1}, {'done': True}]
    assert closed == [1, 1]


async def test_a_streaming_route_requires_a_login_before_its_body_runs(eph, client, router):
    ran = []

    @router.get('/feed', requires_login=True)
    def feed() -> typing.Generator[int, None, None]:
        ran.append(1)
        yield 1

    eph.include(router)
    assert client.get('/feed').status_code == 401
    assert (await call(eph, 'feed'))['error']['code'] == 'UNAUTHORIZED'
    assert ran == []


def test_a_routers_own_prefix_and_plain_routers(eph, client):
    router = Router(eph, prefix='/v1')
    router.get('/ping')(lambda: 'pong')
    eph.include(router, prefix='/api')
    assert client.get('/api/v1/ping').json() == 'pong'

    plain = APIRouter()
    plain.get('/plain')(lambda: 'plain')
    eph.include(plain)
    assert client.get('/plain').json() == 'plain'


def test_include_needs_a_fastapi_app():
    quart = pytest.importorskip('quart')
    with pytest.raises(RuntimeError, match='requires a FastAPI app'):
        Ephaptic.from_app(quart.Quart(__name__)).include(Router())


async def test_a_router_can_be_created_before_the_instance(app, client):
    router = Router()
    router.get('/early')(lambda: 'ok')
    assert 'early' in package.ephaptic._EXPOSED_FUNCTIONS

    eph = Ephaptic.from_app(app)
    eph.include(router)
    assert client.get('/early').json() == 'ok'
    assert await call(eph, 'early') == {'result': 'ok'}


async def test_a_router_can_be_created_after_the_instance(eph, client):
    router = Router()
    router.get('/late')(lambda: 'ok')
    assert await call(eph, 'late') == {'error': {'code': 'NOT_FOUND', 'message': "Function 'late' not found.", 'data': None}}

    eph.include(router)
    assert client.get('/late').json() == 'ok'
    assert await call(eph, 'late') == {'result': 'ok'}


async def test_an_unbound_router_says_so(app, client):
    router = Router()
    router.get('/orphan')(lambda: 'ok')
    app.include_router(router)
    with pytest.raises(RuntimeError, match='Router for /orphan is not bound'): client.get('/orphan')
    with pytest.raises(RuntimeError, match='Router for /orphan is not bound'): await router._registered['orphan']()


def test_an_unbound_router_refuses_a_duplicate_name():
    router = Router()
    router.get('/a', name='same')(lambda: 1)
    with pytest.raises(ValueError, match="'same' is already registered"): router.post('/b', name='same')(lambda: 2)


def test_a_route_without_any_usable_name(router):
    with pytest.raises(ValueError, match="Could not resolve an RPC name for '/{id}'"): router.get('/{id}')(lambda id: id)


async def test_the_handler_and_options_may_be_positional(eph, client, router, clock):
    handler = lambda: 'ok'
    assert router.get('/a', handler, {'limit': '1/m', 'requires_login': True, 'name': 'renamed'}) is handler
    router.get('/b', handler, {'rate_limit': '1/m'})
    eph.include(router)

    assert client.get('/a').status_code == 401
    assert [client.get('/a', headers={'X-User': 'alice'}).status_code for _ in range(2)] == [200, 429]
    assert [client.get('/b').status_code for _ in range(2)] == [200, 429]
    assert {'renamed', 'b'} <= set(eph._exposed_functions)


def test_mistakes_in_a_route_declaration_are_explained(router):
    with pytest.raises(TypeError, match='must be an options mapping'): router.get('/a', print, 'name')
    with pytest.raises(TypeError, match=r'Unknown Router option\(s\): auth, cache'): router.get('/a', print, {'cache': 1, 'auth': 1})
    with pytest.raises(TypeError, match='must be the handler'): router.get('/a', {'name': 'a'})
    with pytest.raises(ValueError, match='unit'): router.get('/a', limit='5/fortnight')(lambda: 1)
    assert not router._registered


class Public(pydantic.BaseModel):
    name: str


class Account(Public):
    password: str


@known_bug("a route's response_model only reaches FastAPI, so RPC callers receive the unfiltered object")
async def test_response_model_also_filters_rpc_results(eph, client, router):
    @router.get('/me', response_model=Public)
    def me(): return Account(name='alice', password='hunter2')
    eph.include(router)

    assert client.get('/me').json() == {'name': 'alice'}
    assert await call(eph, 'me') == {'result': {'name': 'alice'}}


@known_bug('Depends() parameters are ordinary arguments over RPC, so a caller can simply supply the value of the dependency')
async def test_a_dependency_cannot_be_supplied_by_an_rpc_caller(eph, client, router):
    def current_user(request: Request): return request.headers.get('X-User')

    @router.get('/profile')
    def profile(user: str = Depends(current_user)): return user
    eph.include(router)

    assert client.get('/profile?user=admin', headers={'X-User': 'alice'}).json() == 'alice'
    assert (await call(eph, 'profile', 'admin', auth='alice')).get('result') != 'admin'


@known_bug("each route appends its own guard to the caller's `dependencies` list, so routes sharing one inherit each other's login and rate limit")
def test_routes_may_share_a_dependencies_list(eph, client, router):
    common = []
    router.get('/private', requires_login=True, dependencies=common)(lambda: 'private')
    router.get('/public', dependencies=common)(lambda: 'public')
    eph.include(router)

    assert client.get('/private').status_code == 401
    assert client.get('/public').status_code == 200


@known_bug('the router iterates blocking generators on the event loop, which stalls every other connection while they work')
async def test_blocking_generators_run_outside_of_the_event_loop_thread(eph, router):
    @router.get('/threads')
    def threads() -> typing.Generator[int, None, None]: yield threading.get_ident()

    async with open_connection(eph) as peer:
        frames = await peer.stream('threads')
    assert 'chunk' in frames[1]
    assert frames[1]['chunk'] != threading.get_ident()
