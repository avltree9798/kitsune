# Kitsune (狐)

A Laravel-style web framework for Python. Routes, controllers, middleware, form requests, validation, sessions, authentication, policies,
migrations, seeders, factories, an `artisan`-style console (**`shokunin`**, 職人) and a testing toolkit, with
[Pyloquent](https://github.com/avltree9798/pyloquent) (an Eloquent for Python) as the ORM.

```bash
pip install -e .                  # from this repository (not yet on PyPI)
kitsune new blog && cd blog
pip install -r requirements.txt
python shokunin migrate --seed
python shokunin serve             # http://127.0.0.1:8000
python shokunin test
```

Everything database-related is `async` (Pyloquent is async-first); controllers may be `async def` or plain `def`.

## A taste

```python
# routes/api.py
from kitsune.facades import Route
from app.http.controllers.post_controller import PostController

Route.api_resource("posts", PostController)                 # index, store, show, update, destroy
Route.get("/me", lambda request: request.user("api")).middleware("auth:api")
```

```python
# app/http/controllers/post_controller.py
class PostController(Controller):
    def __init__(self):
        super().__init__()
        self.middleware("auth:api", except_=["index", "show"])

    async def index(self):
        return await Post.published().order_by("id").get()          # local scope, JSON out

    async def store(self, form: StorePostRequest, request: Request):  # validated before the method runs
        user = await request.user("api")
        return response.json(await Post.create({**form.validated(), "user_id": user.id}), 201)

    async def show(self, post: Post):                                 # implicit model binding: 404 if missing
        return post

    async def update(self, post: Post, form: StorePostRequest):
        await self.authorise("update", post)                          # app/policies/post_policy.py is auto-discovered
        post.fill(form.validated())
        await post.save()
        return post
```

```python
# tests
async def test_policy_blocks_other_users(client, alice, bob):
    client.with_token("tok-bob")
    (await client.put_json(f"/api/posts/{post.id}", {"title": "Hijack"})).assert_forbidden()
```

## Laravel → Kitsune

| Laravel | Kitsune |
|---|---|
| `bootstrap/app.php` (`Application::configure()->withRouting()...->create()`) | `bootstrap/app.py` (`Application.configure(...).with_routing(...).create()`) |
| `artisan` | `shokunin` (`python shokunin list`) |
| Service container, providers, facades | `Container`, `ServiceProvider` (`register`/`boot`, async `startup`/`shutdown`), `kitsune.facades` |
| `Route::get`, groups, `resource`, `apiResource`, route model binding | `Route.get`, `Route.prefix(...).middleware(...).group(...)` or `with`, `resource`, `api_resource`, type-hinted models |
| Middleware (global/group/alias/parameters, `throttle`, CORS, trim strings) | same: `m.alias(...)`, `throttle:60,1`, `auth:api`, `can:update,post` |
| `FormRequest`, `$request->validate()`, ~55 rules, `Rule::unique`, `Password::min` | `FormRequest`, `await request.validate(...)`, `Rule.unique(...)`, `Password.min(8)` |
| Eloquent | **Pyloquent** (`kitsune.database.Model` adds route binding): relations, scopes, soft deletes, events, casts |
| Migrations, seeders, factories | Pyloquent `Migration`, `Seeder`, `Factory`; `shokunin migrate`, `migrate:rollback`, `migrate:fresh`, `db:seed` |
| Session, flash, `old()`, `$errors`, CSRF | file/array sessions (signed cookie), flash lifecycle, `old()`, `errors`, `VerifyCsrfToken` |
| Auth guards (session/token), `Auth::attempt`, Gate, policies | `Auth.attempt`, session + token guards, `Gate`, policies auto-discovered at `app/policies/<model>_policy.py` |
| Blade | **Jinja2** (layouts, escaping, `route()`, `csrf_field()`, `old()`, `errors`) |
| API resources | `JsonResource`, `.collection()`, `when()`, `merge_when()` |
| `make:model/controller/request/middleware/policy/provider/seeder/factory/command/event/listener/test/migration` | the same names under `shokunin make:...` |
| `route:list`, `tinker`, `serve`, `about`, `inspire`, `key:generate` | the same |
| HTTP tests (`actingAs`, `assertJson`, `Event::fake`) | `kitsune.testing`: `client.acting_as`, `assert_json_*`, `Event.fake()` |

## Differences you should know about

- **Async.** `await request.user()`, `await Auth.attempt(...)`, `await Gate.allows(...)`. `Auth` user lookups hit the database, so they cannot be sync.
- **Config** files expose a `config = {...}` dict. Python keywords get a trailing underscore: `except_`, `Rule.in_`, `RateLimiter.for_`.
- **Views are Jinja2, not Blade syntax.** Templates are developer-authored code: never render a template built from user input.
- **`request.expects_json()`** is also true for JSON-bodied requests, so API clients get JSON errors without sending `Accept`.
- **Spelling is British** (`authorise`, `colour`).

## Not implemented (v0.1)

Queues and jobs, mail, notifications, file storage/filesystem disks, broadcasting, task scheduling, localisation, caching tags/Redis wiring in
config, email verification and password reset, remember-me, rate-limit persistence across processes (limits are per-process), WebSockets,
terminable middleware, middleware priority sorting, and the ~54 less common validation rules (`mimetypes`, `dimensions`, `current_password`, ...).

## Security notes

- Sessions: signed cookie (`APP_KEY`), ids validated before touching the filesystem, regenerated on login, `HttpOnly` + `SameSite=Lax`.
- CSRF is on for the `web` group (skipped when `APP_ENV=testing`). Passwords: scrypt with a dummy hash for unknown users.
- `make:*` and `kitsune new` validate names and refuse to write outside their target directory.
- `X-Forwarded-For` is ignored unless the peer is in `app.trusted_proxies`.
- The `file` cache driver uses Pyloquent's `FileStore`, which pickles values: keep `storage/framework/cache` private.
- Set `APP_DEBUG=false` in production; debug pages expose stack traces.

## Built on

Kitsune is MIT-licensed and *depends on* (does not copy) permissively licensed projects:
[Pyloquent](https://github.com/avltree9798/pyloquent) (MIT), [Starlette](https://www.starlette.io) (BSD-3-Clause),
[Jinja2](https://jinja.palletsprojects.com) (BSD-3-Clause), [Uvicorn](https://www.uvicorn.org) (BSD-3-Clause),
[python-multipart](https://github.com/Kludex/python-multipart) (Apache-2.0) and [HTTPX](https://www.python-httpx.org) (BSD-3-Clause).
The design follows [Laravel](https://laravel.com), which is MIT-licensed; Kitsune is an independent project, not affiliated with it.
