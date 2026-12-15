# Kitsune (狐)

A Laravel-style web framework for Python. Routes, controllers, middleware, form requests, validation, sessions, authentication, policies,
migrations, seeders, factories, an `artisan`-style console (**`shokunin`**, 職人) and a testing toolkit, with
[Pyloquent](https://github.com/avltree9798/pyloquent) (an Eloquent for Python) as the ORM.

```bash
pip install kitsune-framework     # the import name is `kitsune`; the PyPI name `kitsune` belongs to another project
kitsune new blog && cd blog
pip install -r requirements.txt
python shokunin migrate --seed
python shokunin serve             # http://127.0.0.1:8000
python shokunin test -- -q
```

Optional extras: `kitsune-framework[redis]`, `[mysql]` (aiomysql), `[pgsql]` (asyncpg), `[sftp]` (asyncssh: SFTP disks and Envoy), `[dusk]` (Playwright), `[pint]` (Ruff). SQLite works out of the box.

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
| `artisan` | `shokunin` (`python shokunin list`; pass pytest options after `--`: `python shokunin test -- -k posts`) |
| Service container, providers, facades | `Container`, `ServiceProvider` (`register`/`boot`, async `startup`/`shutdown`), `kitsune.facades` |
| `Route::get`, groups, `resource`, `apiResource`, route model binding | `Route.get`, `Route.prefix(...).middleware(...).group(...)` or `with`, `resource`, `api_resource`, type-hinted models |
| Middleware (global/group/alias/parameters, `throttle`, CORS, trim strings) | same: `m.alias(...)`, `throttle:60,1`, `auth:api`, `can:update,post` |
| `FormRequest`, `$request->validate()`, ~55 rules, `Rule::unique`, `Password::min` | `FormRequest`, `await request.validate(...)`, `Rule.unique(...)`, `Password.min(8)` |
| Eloquent | **Pyloquent** (`kitsune.database.Model` adds route binding): relations, scopes, soft deletes, events, casts |
| Migrations, seeders, factories | Pyloquent `Migration`, `Seeder`, `Factory`; `shokunin migrate`, `migrate:rollback`, `migrate:fresh`, `db:seed` |
| Session, flash, `old()`, `$errors`, CSRF | array/file/database/cache/cookie sessions (signed cookie id), flash lifecycle, `old()`, `errors`, `VerifyCsrfToken` |
| Auth guards (session/token), `Auth::attempt`, Gate, policies | `Auth.attempt`, session + token guards, `Gate`, policies auto-discovered at `app/policies/<model>_policy.py` |
| Blade, components | **Blade** (`*.blade.html`, compiled to cached Python: `@if/@foreach/@extends/@section/@push/@include/@auth/@can/@error/@json/@class`, `<x-component>` with slots, `@props`, `@aware`) and **Jinja2**, side by side |
| API resources | `JsonResource`, `.collection()`, `when()`, `merge_when()` |
| `make:model/controller/request/middleware/policy/provider/seeder/factory/command/event/listener/test/migration` | the same names under `shokunin make:...` |
| `route:list`, `tinker`, `serve`, `about`, `inspire`, `key:generate` | the same |
| HTTP tests (`actingAs`, `assertJson`, `Event::fake`) | `kitsune.testing`: `client.acting_as`, `assert_json_*`, `Event.fake()` |

## Differences you should know about

- **Async.** `await request.user()`, `await Auth.attempt(...)`, `await Gate.allows(...)`. `Auth` user lookups hit the database, so they cannot be sync.
- **Config** files expose a `config = {...}` dict. Python keywords get a trailing underscore: `except_`, `Rule.in_`, `RateLimiter.for_`.
- **Blade expressions are Python** (`{{ user.name }}`, `@foreach(items as item)`, `@if(count > 1)`), not PHP; a view is Blade when its file is `name.blade.html`, Jinja2 otherwise. Templates are developer-authored code: never render a template built from user input.
- **`request.expects_json()`** is also true for JSON-bodied requests, so API clients get JSON errors without sending `Accept`.
- **Spelling is British** (`authorise`, `colour`).

## What is in the box

| Area | Highlights |
|---|---|
| HTTP | Starlette-based requests/responses, routing (groups, resources, optional/constrained parameters, model binding, fallback, websocket routes), middleware (aliases, groups, priority, parameters, terminable), CORS, trusted proxies/hosts, maintenance mode, request size limit |
| Validation | ~110 rules, rule objects (`Rule.unique/exists/in_/enum/any_of/dimensions...`, `Password`), form requests, wildcard rules, content-sniffed uploads, PostgreSQL-safe type coercion |
| Database | Pyloquent models with route binding, migrations (including from models and `migrate:diff`), seeders, factories, `db:show`, `db:table`, package-contributed migrations |
| Auth | Session/token/custom guards, remember-me, gates and auto-discovered policies, email verification, password reset, password confirmation, `auth.session`, HTTP basic |
| Sessions & cache | array/file/database/cache/cookie sessions; memory/file/database/Redis caches with tags, locks, `remember`, `flexible` |
| Queues | sync/memory/database/Redis drivers, retries/backoff, unique jobs, chains, batches, job middleware (`WithoutOverlapping`, `RateLimited`, `ThrottlesExceptions`, `Skip`), failed jobs, queued listeners/mail/notifications |
| Mail & notifications | Mailables (declarative or fluent), Markdown mail, SMTP (STARTTLS/SSL/AUTH), failover, mail/database/log/broadcast/custom channels, on-demand routes |
| Storage | Local disks with path-traversal protection, signed temporary URLs, content-sniffed uploads, `storage:link` |
| Real time | WebSockets, public/private/presence channels, Redis fan-out, `Origin` checks |
| Everything else | Scheduler (`schedule:run/work`), localisation (pluralisation, locale negotiation), `Str`/`Arr`/`Number`/`Uri`, `Http` client with retries, `Process`, `Concurrency`, `Context`, encrypted cookies, `Crypt`, signed URLs |
| Tooling | `shokunin` with 80+ commands and `make:*` generators, `kitsune new`, a test client with Laravel-style assertions, database assertions, `Event/Mail/Queue/Notification/Bus` fakes |

## The ecosystem

Everything below is built in, registered by adding its provider to `bootstrap/providers.py` (or `config/app.py`).

| Laravel | Kitsune | Notes |
|---|---|---|
| S3 / SFTP disks | `Storage` disks `s3`, `sftp` | S3 and S3-compatible (SigV4 in-house), temporary URLs; SFTP verifies the host key |
| Mail transports | `ses`, `mailgun`, `postmark`, `resend`, `sendmail`, `roundrobin` | HTTP APIs, no SDKs |
| Queue / cache drivers | SQS, Beanstalkd; Memcached, DynamoDB | |
| Notification / log channels | Slack, Vonage, Twilio, webhook; Slack, syslog, errorlog | |
| Sanctum | `kitsune.auth.sanctum.SanctumServiceProvider` | personal access tokens with abilities and expiry, SPA cookies |
| Passport | `kitsune.auth.passport.PassportServiceProvider` | OAuth 2 server: authorisation code with PKCE, client credentials, refresh, personal tokens, scopes; RS256 JWTs |
| Socialite | `Socialite` | GitHub, Google, Facebook, GitLab, Bitbucket, LinkedIn, Slack, X |
| Pennant | `Feature` | class and closure features, scopes, database/array stores |
| Scout | `Search`, `Searchable` | database, collection, Meilisearch, Typesense |
| Cashier | `Billable` | Stripe: customers, payment methods, charges, invoices, subscriptions, checkout, signed webhooks |
| Horizon | `kitsune.horizon.HorizonServiceProvider` | supervisors with balancing, metrics, tags, failed jobs, wait alerts, dashboard, `horizon:*` |
| Telescope | `kitsune.telescope.TelescopeServiceProvider` | 17 watchers, batches per request/command/job, redaction, dashboard |
| Pulse | `kitsune.pulse.PulseServiceProvider` | recorders, bucketed aggregates, Redis ingest, `pulse:check`, dashboard |
| Reverb | `kitsune.reverb.ReverbServiceProvider`, `shokunin reverb:start` | a Pusher-protocol server (Echo and pusher-js work unchanged), HTTP API, Redis scaling |
| Dusk | `kitsune.dusk` | Playwright-driven `Browser` with ~100 assertions and waits, page objects, components |
| Vite | `vite()` in templates | hot file, manifest, preloads, CSP nonces; the skeleton ships the setup |
| Livewire, Volt | `kitsune.livewire.LivewireServiceProvider` | server-driven components with signed state and a JS runtime; single-file components; `Livewire.test` |
| Folio | `kitsune.folio.FolioServiceProvider` | `resources/views/pages` become routes: `[id]`, `[Model]`, `[...rest]` |
| Octane | `shokunin octane:start/reload/stop/status` | multi-worker server, shared-memory tables, `Octane.concurrently` |
| Pint, Sail, Envoy, Homestead | `shokunin pint`, `sail:install`, `envoy:run`, `homestead:make` | Ruff-based style fixer, Docker environment, SSH task runner, Vagrant box |

## Running on Hoshiko

[Hoshiko](https://github.com/avltree9798/hoshiko) runs Python web apps (each a "hoshi") on native CPython, with SQLite-backed kura (stateful objects)
and shared D1-style databases, and Kitsune is its default framework. Scaffold a project for it with `--hoshiko`:

```bash
kitsune new shop --hoshiko && cd shop
pip install -r requirements.txt
hoshiko dev                      # http://127.0.0.1:8787
```

The scaffold adds a `hoshi.toml` (the ASGI app `bootstrap.app:app`, a shared database bound as `DB`) and sets `DB_CONNECTION=hoshiko`,
so models use Pyloquent's `hoshiko` driver and every query goes through Hoshiko's database service. Inside a Hoshiko process:

- **Migrations** are SQL files that Hoshiko applies when a deployment activates. Write migrations as usual, then run
  `python shokunin hoshiko:migrations` to compile them into `database/hoshiko/`. Compiled files keep their numbers and are never
  rewritten; `shokunin migrate` refuses to run against the `hoshiko` connection and points here instead.
- **Storage** (`storage_path()`, logs, file sessions and caches, the local disk, uploads) lives in the persistent directory Hoshiko
  provides in `HOSHIKO_STORAGE_DIR`, because a deployment's source is an immutable copy that the next version replaces.
- **Configuration** comes from Hoshiko too: the app's `[vars]` and secrets are visible to `env()`, so keep `APP_KEY` and other
  credentials out of the deployed `.env` and store them as secrets instead
  (`python shokunin key:generate --show | hoshiko secret put APP_KEY --app shop`; locally, a `.dev.vars` file). Real environment
  variables still win.
- **Kura** (`hoshiko.Kura` subclasses) are plain Hoshiko classes; use `pyloquent.hoshiko.object_manager(ctx)` to run models on a kura's own SQLite database.

## Differences and limitations

- **Blade expressions are Python,** and `@can` checks run without waiting for I/O (a policy that queries the database should be checked in the controller).
- **Time travel in tests:** use [`freezegun`](https://github.com/spulec/freezegun) (`with freeze_time(...)`); the scheduler and signed URLs read the wall clock.
- **Pyloquent limits.** `insert_or_ignore` always reports success. `migrate:fresh` is implemented by Kitsune itself (it drops every table on SQLite, MySQL and PostgreSQL); `migrate:rollback` uses Pyloquent's runner.
- **`distinct`** compares list positions (`items.*.name`); it does not compare keys of mappings.
- **Processes:** the memory cache and memory queue are per-process. Use the database or Redis drivers for several workers.
- **Python 3.10-3.12**, tested on SQLite, MySQL 8.4 and PostgreSQL 16 with 100% line and branch coverage.

## Security notes

- Sessions: signed cookie (`APP_KEY`), ids validated before touching the filesystem, regenerated on login, `HttpOnly` + `SameSite=Lax`.
- CSRF is on for the `web` group (skipped when `APP_ENV=testing`). Passwords: scrypt with a dummy hash for unknown users.
- `make:*` and `kitsune new` validate names and refuse to write outside their target directory.
- `X-Forwarded-For` is ignored unless the peer is in `app.trusted_proxies`.
- Caches, sessions and queued payloads are JSON (never pickle), and queued classes are only loaded when they are registered as jobs, listeners, mailables or notifications.
- Signed URLs cover the path and query only (never the host); cookies are encrypted; uploads are identified by content, not by the client's `Content-Type`.
- Set `APP_DEBUG=false` in production; debug pages expose stack traces.

## Built on

Kitsune is MIT-licensed and *depends on* (does not copy) permissively licensed projects:
[Pyloquent](https://github.com/avltree9798/pyloquent) (MIT), [Starlette](https://www.starlette.io) (BSD-3-Clause),
[Jinja2](https://jinja.palletsprojects.com) (BSD-3-Clause), [Uvicorn](https://www.uvicorn.org) (BSD-3-Clause),
[python-multipart](https://github.com/Kludex/python-multipart) (Apache-2.0), [HTTPX](https://www.python-httpx.org) (BSD-3-Clause),
[cryptography](https://cryptography.io) (Apache-2.0/BSD-3-Clause) and [websockets](https://websockets.readthedocs.io) (BSD-3-Clause).
The design follows [Laravel](https://laravel.com), which is MIT-licensed; Kitsune is an independent project, not affiliated with it.

## Development

```bash
pip install -e '.[dev,redis,mysql,pgsql]'
pytest --cov                                  # SQLite; coverage must stay at 100%
KITSUNE_TEST_DB=mysql pytest                  # also: pgsql (see tests/conftest.py for the connection settings)
```
