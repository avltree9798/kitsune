# Changelog

## 0.3.0

Kitsune on [Hoshiko](https://github.com/avltree9798/hoshiko): native Python apps with SQLite-backed kura and shared databases.

- **Hoshiko:** Kitsune is Hoshiko's default framework. `kitsune new NAME --hoshiko` (and `hoshiko new NAME`) writes a `hoshi.toml`, uses the `hoshiko` database
  connection and compiles the skeleton migrations; `shokunin hoshiko:migrations` compiles migrations to Hoshiko SQL; `storage_path()` follows
  `HOSHIKO_STORAGE_DIR` so logs, sessions, caches and uploads outlive a deployment; `shokunin migrate` refuses the `hoshiko` connection.
  Hoshiko `[vars]` and secrets (for example `APP_KEY`) are visible to `env()`.
- Requires Pyloquent 0.7.0 or later (its Hoshiko drivers).

## 0.2.0

The Laravel ecosystem, built in. Drivers, packages and tools that used to be "not covered" now ship with the framework (optional pieces are extras, never SDKs).

- **Storage, mail, queue, cache, notifications, logging:** S3 and SFTP disks; SES, Mailgun, Postmark, Resend, sendmail and round-robin transports; SQS and Beanstalkd queues;
  Memcached and DynamoDB caches; Slack, Vonage, Twilio and webhook notifications; Slack, syslog and errorlog log channels. SigV4 signing is in-house.
- **Packages:** Sanctum, Passport (OAuth 2 server with PKCE and RS256 JWTs), Socialite, Pennant, Scout (database, collection, Meilisearch, Typesense), Cashier (Stripe).
- **Products:** Horizon, Telescope and Pulse (all built on new observation `Taps` that cost nothing when unused), Reverb (a Pusher-protocol WebSocket server with Redis scaling,
  plus `reverb` and `pusher` broadcast drivers and the Echo auth endpoints), Dusk (Playwright), Vite (with a skeleton setup).
- **Frontend:** a Blade compiler (`*.blade.html`, compiled to cached Python) with components, slots, `@props`/`@aware`, class components, dynamic components and custom
  directives; Livewire-style components with a JavaScript runtime, events, validation, lazy loading, children, pagination and uploads; Volt single-file components;
  Folio page routing; `Livewire.test`.
- **Tooling:** Octane (`octane:start/reload/stop/status`, shared tables, concurrent tasks), Sail, Pint (Ruff), Envoy (SSH task runner), Homestead; `view:cache`, `view:clear`, `make:view --blade`, `make:livewire`, `make:volt`.
- **Fixes along the way:** `authorize.html` is now included in the wheel; test databases are truncated instead of rebuilt for every test; coverage follows subprocesses.

## 0.1.0

First release. A Laravel-style framework for Python on Starlette and Pyloquent: routing, middleware, validation, sessions, authentication
and authorisation, caching, queues, mail, notifications, storage, WebSockets and broadcasting, scheduling, localisation, the `shokunin`
console with generators, the `kitsune new` installer and a testing toolkit.

The PyPI distribution is `kitsune-framework`; the import name is `kitsune`.
