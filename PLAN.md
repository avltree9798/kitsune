# Kitsune (狐) — plan

A Laravel-style web framework for Python, with Pyloquent as its Eloquent.
CLI: `shokunin` (職人, "master craftsman") — Kitsune's `artisan`. Installer: `kitsune new <name>`.

Status (2026-12-12): **feature complete for 0.1.0; 820 tests; 100% line and branch coverage on SQLite, and the suite passes on MySQL 8.4 and
PostgreSQL 16.** Every row of the completeness programme (section 9) is implemented and tested. Remaining: publishing (GitHub repo, CI, PyPI trusted
publisher registered by the owner, tag `v0.1.0`).

---

## 1. Laravel audit (source: laravel/docs 12.x, read from the repository)

Laravel's documentation has ~75 framework topics. Triage for v0.1:

| Area | Laravel's behaviour worth matching | v0.1 |
|---|---|---|
| Request lifecycle | `bootstrap/app.php` builds the app (`Application::configure()->withRouting()->withMiddleware()->withExceptions()->create()`); kernel → providers register then boot → router → middleware pipeline → response | **Yes** (same fluent builder) |
| Service container & providers | bind/singleton/instance/alias, auto-wiring by type hint, `register()` then `boot()` | **Yes** |
| Facades | static proxy to container service, swappable for fakes | **Yes** |
| Routing | verbs, params (`{id?}`, `where*`), names, groups (prefix/name/middleware/controller), resource/apiResource, implicit model binding (`{user:slug}`), fallback, redirect/view routes | **Yes** |
| Middleware | global / group / alias / parameters (`throttle:60,1`) / controller middleware / exclusion; *terminable* and *priority sorting* | **Yes**, except terminable + sorting (documented gap) |
| CSRF | session token, `_token` / `X-CSRF-TOKEN` / `X-XSRF-TOKEN`, `except` list, skipped when testing | **Yes** |
| Controllers, Requests, Responses | resource controllers, invokable, `input/only/except/has/filled`, JSON, redirects with flash | **Yes** |
| Validation | ~109 rules, `bail/nullable/sometimes`, wildcards, custom messages/attributes, `FormRequest`, rule objects, `after` hooks | **Yes**, ~55 most-used rules; the rest listed as gaps |
| Session | drivers, flash/old input, `errors` bag shared to views | **Yes** (array + file) |
| Views / Blade | layouts, escaping, directives | **Yes via Jinja2** (not Blade syntax — deliberate) |
| Authentication | guards + providers, session & token guards, `attempt`, `Auth::user()`, `auth`/`guest` middleware | **Yes** |
| Authorisation | gates, policies, `can:` middleware, `authorise()` | **Yes** |
| Hashing | bcrypt/argon | **Yes** (scrypt/PBKDF2 — stdlib, no C deps) |
| Errors & logging | Handler `render`/`report`, JSON vs HTML, debug page, channels/stack | **Yes** |
| Artisan | signature DSL (`{name} {--m|migration}`), `make:*`, `migrate*`, `route:list`, `tinker`, `serve`, closures in `routes/console` | **Yes** |
| Events, cache, rate limiting | dispatcher + subscribers, `Cache::remember`, named limiters | **Yes** |
| API resources | `JsonResource`, collections, conditional attributes | **Yes** |
| Testing | HTTP tests, `actingAs`, fluent JSON assertions, `RefreshDatabase`, `Event::fake` | **Yes** (async client) |
| Seeding / factories | seeders, `call()`, model factories | **Yes**, via Pyloquent's `Factory` |
| Queues, mail, notifications, storage, broadcasting, scheduling, localisation, Sanctum/Passport/Socialite, Octane, Cashier… | | **No** — out of scope, listed in README |

Deliberate deviations (Python realities): everything that touches the database is `async`
(`await request.user()`, `await Auth.attempt()`); routes live in plain Python; config files expose a
`config = {…}` dict; `where`/`for`-style keyword clashes use a trailing underscore (`except_`, `for_`).

## 2. Pyloquent audit (v0.5.2: source, README, DOCUMENTATION.md, and runtime probes)

**Reuse directly (do not reimplement):** `Model`, `QueryBuilder`, relations (all 11 kinds), `Collection`,
`SoftDeletes`, events/observers, casts, `ConnectionManager` (+ `transaction()`), `SchemaBuilder`/`Blueprint`,
`Migration`, `MigrationRunner`, **`MigrationCreator`**, **`migrations.generator.generate_create_migration(s)` and
`generate_diff_migration`** (model → migration, model-vs-live-DB diff), `Factory`, `CacheManager`/stores, `sync` helpers.

**Gaps and doc-vs-code discrepancies found** (each verified by grep or a runtime probe):

1. **Local scopes are documented but not implemented.** Docs show `Post.published().recent()` with
   `def scope_published(self, query)`; `grep scope_` finds nothing outside global scopes and the probe raises
   `AttributeError: published`. → Kitsune needs a shim (metaclass + `QueryBuilder.__getattr__`), or Pyloquent needs the feature.
2. `Model.boot()` / `super().boot()` (docs: global scopes and `cls.on(...)`) — no `boot` method exists on `Model`. *To verify in Phase 0.*
3. `migrate:reset` is documented but absent from Pyloquent's CLI; `MigrationRunner.fresh()` only *rolls back then re-runs* (docs say "drop all").
4. `MigrationRunner` quirks: ran-order uses `ORDER BY executed_at` (second resolution → ties), rollback matches `migration_name in file_path.name` (substring), `_load_migration_class` takes the first `Migration` subclass alphabetically (one class per file).
5. Timestamps are only maintained if `created_at`/`updated_at` are **declared as fields**.
6. `paginate()` returns a plain dict, not a paginator object; `MemoryStore.get` returns `None` for both "missing" and "stored None"; `FileStore` uses `pickle` (safe only while the cache dir is private).
7. Pyloquent's CLI is argparse + a `--config` file; it cannot know about Kitsune's container, so Kitsune wraps the *library* classes, not the CLI.
8. Docs list `Factory` class-level calls (`UserFactory.create()`, `PostFactory.draft().create()`); runtime behaviour *to verify in Phase 0*.

**Outcome (2026-12-12): fixed upstream and released as Pyloquent 0.6.0** (CI green on 3.10–3.12, 100% coverage, `mypy --strict`).
Resolved: items 1 (local scopes), 2 (`boot()` + class-level global-scope API), 3 (`migrate:reset`; `fresh()` documented accurately; runner ordering and
exact-name rollback fixed), 8 (class-level factories), plus the previously unreleased identifier/operator SQL-injection and partial-select fixes.
Kitsune now requires `pyloquent>=0.6.0` and its scope shim has been deleted.
Still open, deliberately: `insert_or_ignore()` always returns `True` (drivers disagree on `execute()`'s return value; needs a driver-level change),
`FileStore` uses `pickle`, `paginate()` returns a dict, timestamps need declared fields. Kitsune's own `migrate:fresh` drops every table
(SQLite path tested only; other dialects untested here).

## 3. Where my earlier work was wrong

- Wrote my own migration stubs and runner glue without first reading Pyloquent's CLI/generator → duplicated functionality.
  **Fix:** `make:migration` delegates to `MigrationCreator` (done) and gains `--model` via `generate_create_migration`;
  add `migrate:diff` via `generate_diff_migration`; `make:model --migration` uses the generator on the new model.
- Started building before auditing either source. **Fix:** this document, then Phase 0 probes, then code.
- American spellings (`authorize`, `color`, `unauthorized`, `center`, `normalize`, `serializable`). **Fix:** one sweep in Phase 0; British everywhere, identifiers included (`authorise`, `AuthorisationException`, `AuthorisesRequests`, `colour`).
- Sloppy leftovers to clean: dead branches in `Container.bind`, `Gate` policy invocation, `Dispatcher._call`, `Router.scoped`, `to_snake_dict`, unused imports.

## 4. Architecture (existing source, `~/dev/kitsune/src/kitsune/`)

`support` (Str, dotenv, helpers, Facade) · `container` · `config` · `foundation` (Application, builder, ServiceProvider) ·
`http` (Request on Starlette, responses, pipeline, kernel, handler, middleware, controller, resources) ·
`routing` (Route, Router, action invoker/model binding) · `validation` · `session` · `view` (Jinja2) ·
`database` (manager, Model shim, Seeder) · `auth` (hash, guards, gate, middleware) · `cache` · `events` · `log` ·
`console` (signature parser, kernel, ~30 commands) · `testing` · `facades.py` · `helpers.py` · `skeleton/` (empty — not yet written).

Dependencies: `pyloquent` (MIT), `starlette` (BSD-3-Clause, ASGI primitives: the role Symfony HttpFoundation plays for Laravel), `jinja2` (BSD-3-Clause),
`uvicorn` (BSD-3-Clause, server), `python-multipart` (Apache-2.0, used by Starlette for forms), `httpx` (BSD-3-Clause, test-client transport).
Everything else is ours.

**Licensing:** all dependencies are permissive and are *declared*, not copied into the tree, so Kitsune can be released under MIT as your own
framework. Only vendoring their source would oblige us to ship their notices; we don't. The README carries a "Built on" acknowledgement.

## 5. Phases (each ends with passing tests before the next starts)

- **Phase 0, tidy.** Spelling sweep (done); clean the leftovers in §3.
- **Phase 1, HTTP core.** Container, config, Application/builder, router, pipeline, kernel, handler, `Request`/`Response` on Starlette. Tests: routing
  (params, constraints, groups, resource, fallback, 404/405), DI, middleware order/params/exclusion, JSON vs HTML errors, body/JSON/form/multipart input.
- **Phase 2, validation.** Every rule has positive and negative tests; wildcards, `FormRequest`, rule objects, messages.
- **Phase 3, database.** Model route binding, manager, migrations via Pyloquent (`make:migration --model`, `migrate:diff`), seeders, factories, transactions.
- **Phase 4, session, CSRF, views (Jinja2).** Flash, old input, errors bag, CSRF accept/reject, layouts, autoescaping (XSS corpus), template helpers
  (`route()`, `csrf_field()`, `old()`, `errors`).
- **Phase 5, auth.** Hash, session login/logout, token guard, `auth`/`guest`/`can`, gate and policies, timing-safe failed logins.
- **Phase 6, console.** Signature parser, `make:*` output imports and runs, path-traversal rejection, `migrate*`, `route:list`.
- **Phase 7, skeleton and installer.** `kitsune new demo`, `shokunin migrate`, `shokunin serve`, real HTTP check with the generated app's own tests.
- **Phase 8, docs and licence.** README mirroring Laravel's section names, an explicit "not implemented" list, MIT `LICENSE`, "Built on" notes.

Test strategy: pytest-asyncio; one fixture application (`tests/fixture_app`) through the in-process client, plus a subprocess test booting uvicorn
against a generated skeleton.

## 6. Security checklist (verified by tests, not assumed)

Session ids validated before touching the filesystem and cookie-signed; CSRF on state-changing web routes;
Jinja autoescape on; scrypt/PBKDF2 with constant-time compare and dummy-hash on unknown users; `make:*` names
validated and confined to their base directory; `.env` never served (only `public/` is static); debug traces off unless `APP_DEBUG`.

## 7. Decisions

1. Pyloquent gaps: **done**, fixed upstream, released as 0.6.0, Kitsune depends on it.
2. **HTTP substrate: Starlette** (final, 2026-12-12). An earlier decision to write it from scratch was reversed once licensing was confirmed: permissive
   licences, used as dependencies, so Kitsune stays MIT.
3. **Name and location: `Kitsune` / `shokunin` at `~/dev/kitsune`** (confirmed).
4. **Views: Jinja2** (final). An earlier "Blade-style compiler" decision was reversed with the same reasoning. A thin Blade-flavoured layer (`@csrf`-style
   helpers as Jinja globals/extensions) can be added later if wanted.
5. Migrations: `make:migration --model` and `migrate:diff` wrap Pyloquent's generators (not answered; proceeding as planned).

---

## 9. Completeness programme (decided 2026-12-12: "there shan't be any missing features", "we must have 100% coverage")

Goal: nothing in the README's "Not implemented" list remains, MySQL and PostgreSQL are exercised for real, and the suite holds **100% line and branch
coverage** as a CI gate (`--cov-fail-under=100`), as Pyloquent does. Coverage policy: the only exclusion is `kitsune/skeleton/` (project templates, not
framework code; they are tested by generating a project and running its suite). Code that is genuinely unreachable is deleted, not pragma'd. `# pragma: no cover`
is allowed only for `if TYPE_CHECKING` blocks and `__main__` guards.

Research findings that shape this: Docker 29 is running and Homebrew has MySQL 8.3/9.3 and PostgreSQL 14 (real database tests are possible); PyPI `kitsune`
is **taken** (genomics toolkit), so the distribution name is **`kitsune-framework`** (import name stays `kitsune`); `gh` has `repo` + `workflow` scopes;
Laravel 12 has 109 validation rules and 49 are missing here (see list below); PyPI publishing needs a trusted publisher registered by the owner on pypi.org.

| # | Area | Work | Verified by |
|---|---|---|---|
| 1 | Databases | Run the whole suite against SQLite, **MySQL** and **PostgreSQL** (Docker); dialect-aware `drop_all_tables` (FK order / `CASCADE`); lazy connections | `KITSUNE_TEST_DB=mysql\|pgsql` matrix |
| 2 | Migration tooling | `make:migration --model` and `migrate:diff` via Pyloquent's `generate_create_migration` / `generate_diff_migration` | CLI tests on a live DB |
| 3 | Validation | The 49 missing rules (`accepted_if`, `active_url`, `anyof`, `ascii`, `contains`, `current_password`, `date_equals`, `decimal`, `declined_if`, `dimensions`, `doesnt_*`, `encoding`, `enum`, `exclude*`, `extensions`, `hex_color`, `in_array*`, `list`, `mac`, `max/min_digits`, `mimetypes`, `missing*`, `multiple_of`, `present_*`, `prohibited_*`, `prohibits`, `required_array_keys`, `required_if_accepted/declined`, `timezone`, `ulid`) | positive + negative test per rule |
| 4 | Security primitives | `Crypt` (Fernet), `EncryptCookies`, signed URLs (`URL.signed_route`, `signed` middleware), remember-me | tamper/expiry tests |
| 5 | Storage | `Storage` facade: local + public disks, `storage:link`, put/get/delete/exists/files/url/download, traversal-proof paths, `UploadFile.store()` | traversal corpus |
| 6 | Cache | tags, `lock()`, database and Redis stores (Redis via Docker), `cache:clear` | per-store matrix |
| 7 | Rate limiting | persist in the cache store so limits hold across processes | two-app-instance test |
| 8 | Queues | `Job`, `dispatch`, delay/chain/`on_queue`, `tries`/`backoff`/`failed()`, sync + memory + **database** drivers, `queue:work/failed/retry/flush`, queued listeners | full lifecycle tests |
| 9 | Mail | `Mailable`, `Mail.to().send()/queue()`, log/array/**SMTP** drivers (SMTP tested against a local server), attachments, `Mail.fake()` | real SMTP sink |
| 10 | Notifications | `Notification`, `notify()`, mail/database/log channels, read/unread, `Notification.fake()` | |
| 11 | Scheduling | `Schedule`: cron + fluent frequencies, `without_overlapping`, `schedule:run/work/list` | frozen-clock tests |
| 12 | Localisation | `lang/<locale>/`, `trans()`/`__()`, `trans_choice`, locale per request, localised validation messages | |
| 13 | WebSockets + broadcasting | ASGI websocket support, `Route.websocket`, auth, channels, `ShouldBroadcast`, memory + Redis drivers | real uvicorn websocket test |
| 14 | Auth extras | email verification (`verified`), password reset broker, `MustVerifyEmail` | end-to-end flows |
| 15 | HTTP internals | terminable middleware, middleware priority sorting, maintenance mode (`down`/`up`), `EncryptCookies` ordering | |
| 16 | Utility services | `Http` client (+ `fake()`), `Process`, `Concurrency`, `Context`, fluent `Stringable`, `vendor:publish` | |
| 17 | Console | `make:job/mail/notification/rule/observer/scope/exception/channel`, `queue:*`, `schedule:*`, `down/up`, `cache:clear`, `event:list`, `storage:link` | generated code imports and runs |
| 18 | Coverage | raise 79% to **100%** (lines + branches), enforce in CI | `--cov-fail-under=100` |
| 19 | Publish | `kitsune-framework` on PyPI via trusted publishing; GitHub repo `avltree9798/kitsune` with CI (3.10–3.12 × SQLite/MySQL/PostgreSQL) | |

Deliberate non-goals (design decisions, not gaps): Blade *syntax* (views use Jinja2; layouts/components are available through Jinja), Laravel's
PHP-specific contracts/Pint/Sail/Valet/Homestead/Envoy, and Cashier/Passport/Socialite/Horizon/Telescope/Pulse/Reverb/Octane/Scout (separate Laravel packages, not the framework).

---

## 10. Ecosystem parity programme (decided 2026-12-12: "all tiers must be built")

Rules carried over: British spelling, 100% line+branch coverage gate, real services in tests (Docker/LocalStack, never mocks of our own code), JSON-only
serialisation, optional third-party SDKs as extras (`kitsune-framework[s3]` etc.), one commit per item, CI matrix stays green. Each item below gets an API
mirroring the Laravel docs (British spelling, snake_case), a test file, a README row and a CHANGELOG line. Releases: 0.2.0 = Tier 1, 0.3.0 = Tier 2, 0.4.0 = Tier 3.

### Tier 1 — drivers and small packages (exact API parity)
| # | Item | Notes / verification |
|---|---|---|
| 1.1 | Storage: S3 (+ S3-compatible), SFTP disks | `boto3`/`aioboto3` and `asyncssh` extras; LocalStack + local sshd container; temporary URLs, visibility, directories, streams |
| 1.2 | Mail: SES, Mailgun, Postmark, Resend, sendmail transports | HTTP APIs via our `Http` client; local fake servers asserting exact request shape; `roundrobin` transport |
| 1.3 | Queue: SQS, Beanstalkd | LocalStack SQS; beanstalkd container; delays, visibility timeout, FIFO |
| 1.4 | Cache: Memcached, DynamoDB | memcached container; LocalStack DynamoDB; locks and atomic increment on each |
| 1.5 | Notifications: Slack, Vonage/Twilio SMS, webhook | `SlackMessage` block builder, `routeNotificationFor*`; fake HTTP servers |
| 1.6 | Logging: Slack, syslog, errorlog, stack improvements | `logging.handlers.SysLogHandler`; local UDP syslog sink |
| 1.7 | Sanctum: personal access tokens (abilities, expiry, `tokenCan`), SPA cookie auth, `auth:sanctum` | hashed tokens table + `HasApiTokens` mixin + `sanctum` guard |
| 1.8 | Passport: OAuth2 server (authorisation code + PKCE, client credentials, refresh, personal tokens, scopes) | RFC 6749/7636 conformance tests; JWT via `cryptography` |
| 1.9 | Socialite: OAuth client + providers (GitHub, Google, Facebook, GitLab, Bitbucket, LinkedIn, Slack, X) | state/PKCE, stateless mode; fake provider servers |
| 1.10 | Pennant: feature flags (class + closure features, scopes, database/array stores, rich values) | `Feature.active/for_/define`, `shokunin pennant:*` |
| 1.11 | Scout: search (database, collection, Meilisearch, Typesense drivers), `Searchable` mixin, `scout:import/flush` | Meilisearch/Typesense containers |
| 1.12 | Cashier (Stripe): customers, subscriptions, invoices, checkout, webhooks with signature check | Stripe API fake server + signed webhook fixtures; no live keys |

### Tier 2 — products (parity of capability and API; UIs are served by Kitsune itself)
| # | Item | Definition of "built" |
|---|---|---|
| 2.1 | Horizon | supervisors with auto-balancing, per-queue metrics, job tags, failed-job retry, wait-time alerts, dashboard (server-rendered + JSON API), `horizon` commands |
| 2.2 | Telescope | watchers: requests, queries, exceptions, logs, jobs, mail, notifications, cache, events, models, schedule, gates; filtering/pruning; dashboard; disabled in production by default |
| 2.3 | Pulse | recorders (slow requests/queries/jobs, exceptions, cache, queues, usage), aggregation tables, dashboard cards |
| 2.4 | Reverb | standalone production WebSocket server (`reverb:start`), Pusher-protocol-compatible so existing clients (Laravel Echo/pusher-js) work, scaling over Redis |
| 2.5 | Dusk | browser testing on Playwright: `Browser` API (visit, click, type, assert_see, waits, screenshots, multiple browsers), fixture app served in-process |
| 2.6 | Vite | `@vite`-style `vite()` helper, manifest reader, dev-server detection and HMR tags, `shokunin` scaffolding with a Vite config in the skeleton |

### Tier 3 — frontend and PHP-specific products (what "built" means is decided here)
| # | Item | Definition of "built" |
|---|---|---|
| 3.1 | Blade | a real Blade-syntax compiler (`{{ }}`, `{!! !!}`, `@if/@foreach/@forelse/@switch`, `@extends/@section/@yield/@parent`, `@include`, `@stack/@push`, `@auth/@guest/@can`, `@csrf/@method`, `@error`, `@php`, `@json`, loops variable, comments, `@once`, `@props`, `@class`) compiling to Python; view cache; Jinja stays available |
| 3.2 | Blade components | class and anonymous components (`<x-alert>`), slots, attributes bag, `@props`, dynamic components, `@aware`, component discovery |
| 3.3 | Livewire | server-driven reactive components: `Component` classes with properties/actions/lifecycle hooks/validation/events/file uploads/pagination/lazy loading, a small JS runtime shipped as a static asset, wire:model/click/submit/poll, signed state checksum |
| 3.4 | Volt | single-file components (functional and class API) on top of 3.3 |
| 3.5 | Folio | page-based routing from `resources/views/pages` (`[id]` params, model binding, middleware via Blade directive) |
| 3.6 | Octane | `shokunin octane:start` running the app on uvicorn/granian workers with warm container, per-request state reset, `octane:reload`, concurrent tasks, tables (shared memory cache) |
| 3.7 | Sail | `shokunin sail:install` generating `docker-compose.yml` (app, MySQL, PostgreSQL, Redis, Meilisearch, Mailpit, MinIO) and a `./sail` wrapper |
| 3.8 | Pint | `shokunin pint` code-style runner with a Laravel-ish preset (Ruff-based formatter/linter config), `--test`, `--dirty` |
| 3.9 | Envoy | task runner: `Envoyfile.py` with `@servers/@task/@story` equivalents, parallel tasks, SSH execution (`asyncssh`), `shokunin envoy:run` |
| 3.10 | Homestead | `shokunin homestead:make` generating a Vagrant/Docker VM definition |

Build order: Tier 1 items in the order listed (drivers first, then packages that build on them); Tier 2 after 1.7 (Sanctum) and 1.1; Tier 3 3.1→3.2 first
(everything UI depends on them), then 3.3→3.4→3.5, then the tooling items. Each item is a separate commit; CI must stay green on all nine jobs.

### Status (2026-12-13)

Every item above is built, tested against real services or real browsers where one exists (Redis, MySQL, PostgreSQL, Memcached, Beanstalkd, Meilisearch, Typesense, moto for AWS,
asyncssh, Chromium via Playwright, a real uvicorn server) and held to the 100% line and branch coverage gate. Because the three tiers were finished together, they are released
together as **0.2.0**. Deliberate boundaries: Cashier and Passport are verified against fakes and RFC vectors, not live accounts; `@can` in Blade runs checks that do not wait for I/O.

