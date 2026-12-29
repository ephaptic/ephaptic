"""
Runs FastAPI dependencies for calls which arrive over RPC.

Over HTTP, FastAPI does this. Over RPC there is no HTTP request, so everything here fails closed: a dependency
which needs something only a request has makes the call fail, instead of being skipped.
"""

import inspect
import re
import typing
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from functools import partial
from typing import Any, Callable, Iterable, Optional

from fastapi import params
from fastapi.concurrency import contextmanager_in_threadpool, run_in_threadpool
from fastapi.security import SecurityScopes
from pydantic.fields import FieldInfo
from starlette.background import BackgroundTasks
from starlette.requests import HTTPConnection, Request
from starlette.responses import Response
from starlette.websockets import WebSocket

from ...errors import ServiceError

EMPTY = inspect.Parameter.empty
_HTTP_ONLY_TYPES = (Request, Response, BackgroundTasks, SecurityScopes)
_VARIADIC = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)


class HttpOnlyError(ServiceError):
    code = 'HTTP_ONLY'
    message = 'This function depends on an HTTP request, so it cannot be called over RPC.'
    status_code = 400


class Param(typing.NamedTuple):
    name: str
    type: Any
    default: Any
    depends: Optional[params.Depends]
    marker: Optional[FieldInfo]


def _is_type(annotation, types) -> bool:
    return inspect.isclass(annotation) and issubclass(annotation, types)


def parameters(func: Callable) -> 'list[Param]':
    """The parameters of a route or a dependency, the way FastAPI would look at them."""
    target = func
    while isinstance(target, partial): target = target.func
    if inspect.isclass(target): target = target.__init__
    elif not inspect.isroutine(target): target = type(target).__call__
    try: hints = typing.get_type_hints(target, include_extras=True)
    except Exception: hints = {}

    found = []
    for name, param in inspect.signature(func).parameters.items():
        if param.kind in _VARIADIC: continue
        annotation = hints.get(name, param.annotation)
        metadata = ()
        if typing.get_origin(annotation) is typing.Annotated:
            annotation, *metadata = typing.get_args(annotation)
        candidates = [param.default, *reversed(metadata)]
        found.append(Param(
            name=name,
            type=annotation,
            default=param.default,
            depends=next((c for c in candidates if isinstance(c, params.Depends)), None),
            marker=next((c for c in candidates if isinstance(c, FieldInfo)), None),
        ))
    return found


def is_injected(param: Param) -> bool:
    """Whether the value comes from the framework, and must therefore never be accepted from the caller."""
    return param.depends is not None or _is_type(param.type, _HTTP_ONLY_TYPES + (HTTPConnection,))


def route_dependencies(app, router, endpoint, own: Iterable[params.Depends]) -> 'list[params.Depends]':
    """Every dependency which guards the endpoint over HTTP: from the app, each including router, and the route."""
    def search(routes, inherited):
        for route in routes:
            if getattr(route, 'endpoint', None) is endpoint:
                yield [*inherited, *(getattr(route, 'dependencies', None) or [])]
            elif hasattr(route, 'original_router'):
                # Newer versions of FastAPI refer to an included router, instead of copying its routes.
                included = getattr(getattr(route, 'include_context', None), 'dependencies', None) or []
                yield from search(route.original_router.routes, [*inherited, *included])

    fallback = [*router.dependencies, *own]
    if app is None: return fallback
    # If it was included more than once, it can be reached through any of them.
    return min(search(app.routes, list(app.router.dependencies)), key=len, default=fallback)


class Resolver:
    def __init__(self, stack: AsyncExitStack, connection: Optional[WebSocket], arguments: dict, overrides: dict):
        self.stack = stack
        self.connection = connection
        self.arguments = arguments
        self.overrides = overrides
        self.cache: dict = {}

    async def value(self, param: Param):
        if param.depends is not None:
            return await self.run(param.depends, param.type)

        if _is_type(param.type, _HTTP_ONLY_TYPES): raise HttpOnlyError()
        if _is_type(param.type, HTTPConnection):
            if self.connection is None: raise HttpOnlyError()
            return self.connection

        # A path or query parameter which the route takes as well has the same value in both.
        if param.name in self.arguments and not isinstance(param.marker, (params.Header, params.Cookie)):
            return self.arguments[param.name]

        if param.default is not EMPTY and not isinstance(param.default, FieldInfo): return param.default
        if param.marker is not None and not param.marker.is_required():
            return param.marker.get_default(call_default_factory=True)
        raise HttpOnlyError()

    async def run(self, depends: params.Depends, annotation: Any = EMPTY):
        call = depends.dependency or annotation
        call = self.overrides.get(call, call)
        if depends.use_cache and call in self.cache: return self.cache[call]

        kwargs = {param.name: await self.value(param) for param in parameters(call)}
        kind = call if inspect.isroutine(call) or isinstance(call, partial) or inspect.isclass(call) else type(call).__call__

        if inspect.isasyncgenfunction(kind):
            result = await self.stack.enter_async_context(asynccontextmanager(call)(**kwargs))
        elif inspect.isgeneratorfunction(kind):
            result = await self.stack.enter_async_context(contextmanager_in_threadpool(contextmanager(call)(**kwargs)))
        elif inspect.iscoroutinefunction(kind):
            result = await call(**kwargs)
        else:
            result = await run_in_threadpool(call, **kwargs)

        self.cache[call] = result
        return result
