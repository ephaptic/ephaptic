# Deployment

If you're going to production, you obviously can't connect to `localhost:8000` on your site.

You'll need to connect to the backend part of your site, from the frontend.

But how? Let's show you.

## Docker

For this tutorial, we'll be using Docker containers named `frontend`, `backend`, and `gateway`.

First, set up your file structure.

```
├── backend
│   └── ...
├── frontend
│   └── ...
├── gateway
│    └── nginx.conf
├── docker-compose.yml
├── .gitignore
└── .dockerignore
```

Now, let's create the `docker-compose.yml` file.

```yaml title="docker-compose.yml"
services:
  backend:
    build: ./backend
    expose:
      - "8000"
    networks:
      - internal
    restart: unless-stopped

  frontend:
    build: ./frontend
    depends_on:
      - backend
    expose:
      - "3000"
    environment:
      - NODE_ENV=production
    networks:
      - internal
    restart: unless-stopped

  gateway:
    image: nginx:alpine
    depends_on:
      - frontend
      - backend
    volumes:
      # Mount the `gateway/nginx.conf` into the container.
      - ./gateway/nginx.conf:/etc/nginx/conf.d/default.conf
    networks:
      - internal
    ports:
      - "80:80"
      - "443:443"
    restart: unless-stopped

networks:
  internal:
    driver: bridge
```

Next, we need to create `gateway/nginx.conf`.

```nginx title="nginx.conf"
server {
    listen 80;

    location / {
        proxy_pass http://frontend:3000;

        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        # (no WebSocket upgrade headers here: only /_ephaptic below needs them)

        proxy_read_timeout 300s;
    }

    location /_ephaptic {
        proxy_pass http://backend:8000/_ephaptic;
        proxy_http_version 1.1;

        proxy_set_header Host $host;
        # overwrite (don't append to) whatever the client sent, because ephaptic trusts the first entry
        proxy_set_header X-Forwarded-For $remote_addr;

        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";

        proxy_buffering off;

        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_connect_timeout 60s;
    }

    gzip on;
    gzip_types text/plain text/css application/json application/javascript text/xml application/xml application/xml+rss;
}
```

!!! tip "Rate limiting behind a proxy"
    Behind a reverse proxy, the connection's peer address is the *proxy's* IP, so anonymous (IP-based) rate limits would lump every visitor together. The proxy above forwards the real client IP in `X-Forwarded-For`. In this scenario, you can tell ephaptic which header to read the client IP from:

    ```python
    ephaptic = Ephaptic.from_app(app, ip_header="X-Forwarded-For")
    ```

    Use whichever header your proxy/CDN sets (e.g. `CF-Connecting-IP` for Cloudflare). For comma-separated headers like `X-Forwarded-For`, ephaptic uses the first entry, so make sure your proxy *overwrites* the header. If it appends to it instead (like nginx's `$proxy_add_x_forwarded_for`), the first entry is whatever the client made up.
    
    Only set this when you're behind a proxy. Because otherwise, people can set arbitrary values into `X-Forwarded-For` and fake their origin address.

Now, run `docker compose up --build` and head to [localhost:80](http://localhost:80) in your browser.

!!! tip
    Make sure we remove the `url` option from `connect()` on the frontend, as now it automatically defaults to `/_ephaptic` on the same host.

Congrats! We've got a production-ready ephaptic working!

Well, not fully yet. We still need Redis for horizontal scaling (multiple workers), if you are sending events to specific users with `ephaptic.to(...)`, or using rate limits.

## Redis

Let's modify `backend/src/app.py`:

```python title="backend/src/app.py"
import os

ephaptic = Ephaptic.from_app(app, redis_url=os.getenv("REDIS_URL_BASE")+"/0")
```

Now, we need to pass the base redis url to the backend container, and also create a `redis` container in Docker.

```yaml title="docker-compose.yml"
services:
  backend:
    build: ./backend
    depends_on:
      - redis
    environment:
      REDIS_URL_BASE: "redis://redis:6379"
    expose:
      - "8000"
    networks:
      - internal
    restart: unless-stopped

  frontend:
    ...
  
  gateway:
    ...

  redis:
    image: redis:alpine
    expose:
      - "6379"
    volumes:
      - redis-data:/data
    networks:
      - internal
    restart: unless-stopped
    
networks:
  ...

volumes:
  redis-data:
```

Now, rerun the app.

```console
$ docker compose up --build
```

You may not notice anything, but now, each `uvicorn` worker knows which clients that they have connected, and they're able to talk to each other.

This means, even in a distributed system with hundreds of nodes running the backend container, if they're all hooked up to one Redis instance, an event emitted by one node (`await ephaptic.to(user).emit(event)`) will always reach the node that the target user is connected to, which will then broadcast it to the frontend.

!!! info
    For more information on why this is required, and how it works, head to the [diagram](../diagram.md).