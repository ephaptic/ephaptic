```mermaid
sequenceDiagram
    autonumber
    actor A as User A (Browser)
    participant N4 as Node 4
    participant R as Redis
    participant N0 as (... Nodes 1-30 ...)
    participant N18 as Node 18
    actor B as User B (Browser)

    Note over A, N4: Connected via WebSocket
    Note over B, N18: Connected via WebSocket

    A->>N4: Sends "Hi!"
    N4->>R: PUBLISH "Event for User B"
    
    par Redis Broadcasts to All Nodes
        R->>N4: "Event for User B"
        Note over N4: Checks local connections...<br/>Ignores (User B not connected)
        R->>N18: "Event for User B"
        Note over N18: Checks local connections...<br/>(User B Found!)
        N18->>B: Pushes "Hi!" Event
        R-->>N0: (Other nodes receive it too)
        Note over N0: Ignores (User B not connected)
    end
```

Imagine you have a chat app in production, with 30 nodes (servers), and a load balancer.

Each of your 30 nodes run their own instance of the backend, and you have a load balancer.

Now, imagine you have two users, **User A** and **User B**, who are in a DM with each other.

**User A** loads your chat app in their browser. A WebSocket connection is established between **User A** and a random available node (picked by the load balancer) - in this case, **Node 4**. **User A** sends a message: "Hi!".

The message travels from **User A**'s browser, through the websocket, to **Node 4**.

**Node 4** then receives the message and stores it in the database. However, it also *emits an event* to **User B**.

Now, 29 times out of 30, **User B** will be connected to a different node than **User A**. And in this case, **User B** is actually connected to **Node 18**. But **Node 4** doesn't know that. So **Node 4** uses the Redis Pub/Sub mechanism to publish an event: "Send this `event` to **User B**".

Once this event has been sent, all 30 of your nodes (yes, including **Node 4** itself) receive the message. All 30 of them check whether **User B** is connected to them or not. Most of them see **User B** is not connected, and ignore the message. But **Node 18** sees **User B** connected. So, **Node 18** finds the connected websocket to **User B**, and broadcasts the `event`.

**User B**'s browser picks up the event, and displays the message sent. This all happens in under a second (and the largest part of the delay is the IO between **User A** and **User B**'s network, not Redis).

Now, scale this to **User B** being logged in on their phone, tablet, and laptop. The phone is connected to **Node 4**, the tablet to **Node 9**, and the laptop to **Node 18**.

When **User A** sends another message, **Node 4** broadcasts the message via Redis, and every node receives it, including **Node 4**. From here, **Nodes 4, 9 & 18** all see they have an active connection to **User B**, and broadcast the message (the others ignore it). Now, **User B**'s phone, tablet and laptop all receive the message instantly.

What about a group chat? Imagine Users **C** and **D** join. When **User A** sends a message, the backend now sends the `event` to **User B**, **User C** and **User D**. The flow is the same. The message gets sent out via Redis, and this time the servers check if they have **B**, **C**, or **D** connected. If so, they send the event over the transport.

Redis is also used for rate limits (both on the Router and on `@ephaptic.expose(rate_limit=...)`), so that all your nodes share the same counters.