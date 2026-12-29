import logging

from starlette.middleware.base import BaseHTTPMiddleware
from ...ctx import _scope_ctx
from ...ephaptic import Ephaptic, _active_user_ctx
from ...utils import identity_key

logger = logging.getLogger('ephaptic')

class CtxMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, ephaptic: Ephaptic):
        super().__init__(app)
        self.ephaptic = ephaptic


    async def dispatch(self, request, call_next):
        token = _scope_ctx.set('http')
        user_token = None

        if self.ephaptic._http_identity_loader:
            try:
                user = await self.ephaptic._async(self.ephaptic._http_identity_loader)(request)
                if user is not None:
                    identity_key(user) # raises if it isn't usable as an identity, just like over RPC
                    user_token = _active_user_ctx.set(user)
            except Exception:
                logger.exception("The HTTP identity loader failed; treating the request as anonymous")

        try:
            return await call_next(request)
        finally:
            _scope_ctx.reset(token)
            if user_token is not None: _active_user_ctx.reset(user_token)