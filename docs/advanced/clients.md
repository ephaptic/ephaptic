# The Clients

The tutorial uses `connect()` with a `url` and some `auth`, but the clients can do a bit more than that. Here's everything.

## JavaScript / TypeScript

### Options

```typescript
import { connect } from '@ephaptic/client';

const client = connect({
    url: 'wss://my-backend.app/_ephaptic', // default: `/_ephaptic` on the current host
    auth: { jwt: localStorage.getItem('token') }, // passed straight to your identity loader (must be msgpack-serializable)
    timeout: 30_000, // ms to wait for a call's first response before rejecting with `TIMEOUT` (`Infinity` = never)
    transport: 'websocket', // the default; use 'electron' for IPC (in a renderer you have to ask for it, since `WebSocket` exists there too)
});
```

### Browser vs Node

In the **browser**, the client connects as soon as you call `connect()`.

In **Node** (or anywhere without a `window`), it waits until the first call. That's fine for scripts that call functions, but a script that *only listens for events* never connects at all (it just exits). Kick it off yourself:

```typescript
const client = connect({ url: 'wss://my-backend.app/_ephaptic' });
client.connect(); // browsers do this for you

client.on('SomethingHappened', data => console.log(data.message));
```

!!! tip
    Node 22+ has `WebSocket` built in. On older versions, install a polyfill (like [`ws`](https://www.npmjs.com/package/ws)) and set `globalThis.WebSocket` to it before connecting.

### Connection state

`client.state` is one of `'disconnected'`, `'connecting'`, `'connected'`, `'reconnecting'` or `'closed'`. The client reconnects on its own, and is also an `EventTarget`, so you can watch it happen:

```typescript
client.addEventListener('statechange', () => console.log(client.state));
client.addEventListener('connected', () => console.log('online!'));
client.addEventListener('disconnected', () => console.log('offline :('));
```

`connected` fires again after every reconnect, which makes it the right place to re-fetch anything you might have missed while offline.

When you're done with a client, call `client.disconnect()`. Its state becomes `'closed'` and it stops reconnecting.

## Python

There's a Python client too, in the same package as the server:

```python
import asyncio
from ephaptic.client import connect

async def main():
    client = await connect("wss://my-backend.app/_ephaptic", auth={"jwt": "..."})

    print(await client.add(2, 3)) # calls work just like in TypeScript

    @client.on("SomethingHappened") # an event's fields arrive as keyword arguments
    def on_something(message, code=1, isError=False):
        print(message)

    await asyncio.Event().wait() # keep listening

asyncio.run(main())
```

Unlike the JavaScript client, `connect()` here is `await`ed: it returns once the connection is up. It also takes a `timeout` (seconds, default `30`).

Events registered with `@client.on(...)` can be removed with `client.off(name, func)`, and `client.once(name)` works like `on` but only fires once. `client.state` and `client.on_state_change(callback)` tell you about the connection, and `await client.disconnect()` closes it.

!!! info
    The handler gets the event's fields as **keyword arguments**, so either name **all** of them (like above), or take `**data` to get them all as a dict. If you leave one out, Python raises a `TypeError`, which the client logs instead of running your handler.

## Kotlin

There's also an Android client, over in [`packages/kotlin`](https://github.com/ephaptic/ephaptic/tree/main/packages/kotlin). The CLI can generate a typed `EphapticService` for it:

```console
$ ephaptic generate src.app:ephaptic -o Ephaptic.kt --package-name com.example.app
```
