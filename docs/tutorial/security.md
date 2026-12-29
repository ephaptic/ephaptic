# Authentication

We've covered a lot so far, but we still don't know *who* is sending these requests.

To solve this, let's use a simple login system with <abbr title="JSON Web Tokens">JWTs</abbr>.

First, let's make sure the JWT library is installed on the backend.

```console
$ uv add pyjwt
```

Now, we can edit the backend file.

```python title="backend/src/app.py"
from ephaptic import Ephaptic, ServiceError, active_user
from datetime import datetime, timezone, timedelta
import jwt
import random, string

JWT_SECRET = ''.join(random.choices(string.ascii_letters+string.digits, k=32)) # We would use an actual JWT secret in a `.env` in production!

def generate_token(user_id):
    payload = {
        'sub': str(user_id), # PyJWT (2.10+) insists the subject is a string, or decoding fails later.
        'exp': datetime.now(timezone.utc) + timedelta(weeks=52)
    }
    return jwt.encode(payload, JWT_SECRET, algorithm='HS256')

def verify_token(token):
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=['HS256'])
        return payload['sub']
    except jwt.PyJWTError: # expired, tampered with, or just not a JWT
        return None

@ephaptic.identity_loader # This decorator tells ephaptic the function we are using to load identity, from the auth payload.
def load_identity(auth):
    if not isinstance(auth, dict): # clients that connect without `auth` send nothing at all
        return None
    if token := auth.get("jwt"):
        return verify_token(token)
    return None

@ephaptic.expose
async def login(username: str) -> str: # Expose a login function that returns a JWT.
    # In a real app, we would check a database and hash passwords, but for demonstration purposes, we'll only require the username to log in.
    if username == "admin":
        # Assume the `admin` user has an ID of `1`.
        return generate_token(1)
    
    # A ServiceError reaches the client as-is; a plain Exception would arrive as a generic `INTERNAL` error.
    raise ServiceError("Invalid username.", code="INVALID_LOGIN", status_code=401)

@ephaptic.expose(requires_login=True) # Anyone who isn't logged in gets an `UNAUTHORIZED` error.
async def get_user() -> str:
    return active_user()
```

!!! info "What can I return from the identity loader?"
    A string, an integer, a boolean, or a `UUID`. Anything else (a dict, your Pydantic `User`...) is treated as not logged in, so return the user's ID and look the rest up when you need it.

!!! warning "Restricting origins"
    WebSockets aren't subject to the browser's same-origin policy, so any website could open a connection to your backend. If you rely on credentials which browsers will send, like cookies, you should probably pass an origin allow-list so only your own frontend can connect:

    ```python
    ephaptic = Ephaptic.from_app(app, allowed_origins=["https://myapp.com"])
    ```

    This also turns away clients that don't send an `Origin` header at all, like the Python client.

    Token-based auth (like the JWTs below, sent explicitly in the `auth` object) is not vulnerable to this, since another origin can't read your token out of `localStorage`.

Now, on the frontend, we can do this:

```typescript
const client = connect({
    auth: { jwt: window.localStorage.getItem('token') }
}) as EphapticService;
```

But we haven't got a way to *set* the token in localStorage yet.

So, let's add login handling to the frontend.

=== "React"

    ```typescript title="frontend/src/App.tsx"
    const token = localStorage.getItem('token');

    const client = connect({
        url: "ws://localhost:8000/_ephaptic",
        auth: { jwt: token }
    }) as EphapticService;

    function App() {
        const [user, setUser] = useState<string | null>(null);

        useEffect(() => {
            if (token) {
                client.get_user()
                    .then(setUser)
                    .catch(() => {
                        console.warn("Invalid token.")
                        localStorage.removeItem('token');
                    });
            }
        }, []);

        const handleLogin = async () => {
            const newToken = await client.login("admin"); // In a real app, we'd have a login form with username and password inputs.

            localStorage.setItem('token', newToken);
            window.location.reload(); // Reloading the page re-connects the client with the new auth token.
        };

        const handleLogout = () => {
            localStorage.removeItem('token');
            window.location.reload();
        }

        if (!token) return <button onClick={handleLogin}>Login</button>;
        else return (
            <div>
                <h1>Welcome, {user}</h1>
                <button onClick={handleLogout}>Logout</button>
            </div>
        );
    }
    ```

=== "Svelte"

    ```html title="src/routes/+page.svelte"
    <script lang="ts">
        // Making sure the code only runs in the browser, and not SSR.
        const token = typeof window !== 'undefined' ? localStorage.getItem('token') : null;

        const client = connect({
            url: "ws://localhost:8000/_ephaptic",
            auth: { jwt: token }
        }) as EphapticService;

        let user = $state<string | null>(null);

        onMount(async () => {
            if (token) {
                try {
                    user = await client.get_user();
                } catch {
                    console.warn("Invalid token.")
                    localStorage.removeItem('token');
                }
            }
        });

        async function handleLogin() {
            const newToken = await client.login('admin'); // In a real app, we'd have a login form with username and password inputs.

            localStorage.setItem('token', newToken);
            window.location.reload(); // Reloading the page re-connects the client with the new auth token.
        }

        function handleLogout() {
            localStorage.removeItem('token');
            window.location.reload();
        }
    </script>

    {#if !token}
        <button onclick={handleLogin}>Login</button>
    {:else}
        <h1>Welcome, {user}</h1>
        <button onclick={handleLogout}>Logout</button>
    {/if}
    ```