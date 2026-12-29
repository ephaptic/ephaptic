from . import Encoding
from typing import Any
import msgpack

from collections.abc import Iterator
from datetime import datetime, date
from enum import Enum
from uuid import UUID

import pydantic
from pydantic_core import to_jsonable_python

def default(obj):
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    
    if isinstance(obj, UUID):
        return str(obj)
    
    # These may contain bytes, which msgpack can send and JSON cannot, so only unwrap one level.
    if isinstance(obj, Enum):
        return obj.value

    if isinstance(obj, (set, frozenset)):
        return list(obj)

    if isinstance(obj, pydantic.BaseModel):
        return obj.model_dump(mode='python', by_alias=True)

    # Everything else which pydantic can describe in a schema, e.g. times, durations, decimals and paths.
    if not isinstance(obj, Iterator):
        try: return to_jsonable_python(obj)
        except Exception: ...

    raise TypeError(f"Cannot serialize type '{type(obj)}'.")

class MsgpackEncoding(Encoding):
    def encode(self, data: Any) -> bytes:
        return msgpack.dumps(data, default=default)
    
    def decode(self, data: bytes) -> Any:
        return msgpack.loads(data)