from typing import *
import inspect
import pydantic
from .utils import parse_limit

F = TypeVar('F', bound=Callable[..., Any])
M = TypeVar('M', bound=Type[pydantic.BaseModel])

META_KEY = '_ephaptic_metadata'

EXPOSE_OPTIONS = frozenset({'name', 'response_model', 'response_options', 'rate_limit', 'requires_login', 'hints', 'sig'})

class FunctionRegistry(Dict[str, Callable]):
    """
    The exposed functions by name, and the options each name was exposed with.
    The options belong to the name and not to the function, since one function can be exposed under several.
    """
    def __init__(self, *args):
        super().__init__(*args)
        self._options: Dict[str, tuple] = {}

    def register(self, name: str, func: Callable, options: Dict[str, Any]):
        self[name] = func
        self._options[name] = (func, options)

    def options(self, name: str) -> Dict[str, Any]:
        func, options = self._options.get(name, (None, {}))
        if func is self[name]: return options
        return getattr(self[name], META_KEY, {}) # it was assigned directly

    def copy(self) -> 'FunctionRegistry':
        copy = FunctionRegistry(self)
        copy._options = dict(self._options)
        return copy

class Expose:
    def __init__(self, registry: Dict[str, Callable]):
        self.registry = registry

    @overload
    def __call__(self, func: F) -> F:
        ...

    @overload
    def __call__(
        self,
        *,
        name: Optional[str] = None,
        response_model: Optional[type] = None,
        response_options: Optional[dict[str, Any]] = None,
        rate_limit: Optional[str] = None,
        requires_login: bool = False,
        hints: Optional[dict[str, Any]] = None,
        sig: Optional[inspect.Signature] = None,
    ):
        ...

    def __call__(self, func=None, **kwargs):
        unknown = set(kwargs) - EXPOSE_OPTIONS
        if unknown:
            raise TypeError(
                f"Unknown option(s) for @expose: {', '.join(sorted(unknown))}. "
                f"Valid options are: {', '.join(sorted(EXPOSE_OPTIONS))}."
            )

        def inject(f: F) -> F:
            name = kwargs.get('name') or f.__name__

            # Options which aren't given are taken over from an earlier @expose, so that stacking them never drops a `requires_login`.
            meta = {**getattr(f, META_KEY, {}), **kwargs}
            if kwargs.get('rate_limit'): meta['rate_limit'] = parse_limit(kwargs['rate_limit'])

            if isinstance(self.registry, FunctionRegistry): self.registry.register(name, f, meta)
            else: self.registry[name] = f

            try: setattr(f, META_KEY, meta)
            except AttributeError: ... # e.g. bound methods

            return f
        
        if func is not None and callable(func):
            return inject(func)
        
        return inject
    
class Event:
    def __init__(self, registry: Dict[str, Type[pydantic.BaseModel]]):
        self.registry = registry


    @overload
    def __call__(self, model: M) -> M:
        ...

    @overload
    def __call__(
        self,
        *,
        name: Optional[str] = None,
    ) -> Callable[[M], M]:
        ...

    def __call__(self, model=None, **kwargs):
        def inject(m: M) -> M:
            self.registry[kwargs.get('name') or m.__name__] = m

            setattr(m, META_KEY, {**vars(m).get(META_KEY, {}), **kwargs}) # `vars`, because a subclass is a different event

            return m
        
        if model is not None and isinstance(model, type) and issubclass(model, pydantic.BaseModel):
            return inject(model)
        
        return inject


class IdentityLoader:
    def __init__(self, setter: Callable[[Callable], None]):
        self.setter = setter

    def __call__(self, func: F) -> F:
        self.setter(func)
        return func

class ExceptionHandler:
    def __init__(self, registry: Dict[Type[BaseException], Callable]):
        self.registry = registry

    def __call__(self, exc_type: Type[BaseException]):
        def decorator(func: F) -> F:
            self.registry[exc_type] = func
            return func

        return decorator

class Error:
    def __init__(self, registry: Dict[str, type]):
        self.registry = registry

    def __call__(self, cls=None, *, code: Optional[str] = None):
        def inject(c: type) -> type:
            self.registry[code or getattr(c, 'code', c.__name__)] = c
            return c

        if cls is not None and isinstance(cls, type):
            return inject(cls)

        return inject