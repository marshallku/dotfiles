# 110: Rust Patterns

**Category:** CODE & DESIGN (100-199)
**Last Updated:** 2026-12-08

Rust is a main language here (aide, copad, tmx, blog, gitgarden; axum services, CLIs, a GTK/terminal
app, tokio everywhere). Each rule names the incident behind it — the owner's own history (commit or
review finding) or a public post-mortem. Formatting is rustfmt's; naming is the compiler's.

## Enforcement

`scripts/rust-lints/lints.toml` is the lint set: `unwrap_used`, `string_slice`,
`cast_possible_truncation`, `cast_sign_loss`, `cast_possible_wrap`, `let_underscore_must_use`,
`unused_result_ok`. The harness reports hits only on lines a change adds: as feedback after each edit,
and as a commit gate through `/cross-review` (`rust_lints.py check --cached`). A deliberate exception is
`#[expect(clippy::<lint>, reason = "<why this cannot go wrong here>")]` on the smallest item — never
`#[allow]`, which stays silent when the reason stops being true. Clippy does not lint macro-expanded
code, so the rules below still apply inside `macro_rules!`. For CI, `rust_lints.py template` prints
`[workspace.lints]`, `overflow-checks` and `clippy.toml` for a repo.

## Panics

- No `unwrap()` outside tests. Data from outside the process — HTTP, files, env, user input, another
  service, **and config the system generates itself** — returns an error. (gitgarden: 16 panic fixes,
  all `unwrap`/`panic!` on GitHub responses or a user-supplied year; Cloudflare 2025-11-18: a generated
  feature file over a limit hit `unwrap()` in the proxy and took the network down.)
- `expect` only for an invariant the code guarantees, with the message saying why it holds:
  `.expect("regex literal is valid")`, `.expect("writing to a String cannot fail")`. Startup
  configuration that must exist may `expect("MONGO_HOST must be set")` once in `main`.
- `Mutex::lock().unwrap()` is allowed (`allow-unwrap-types`): poisoning means another thread already
  panicked.
- A config or rules reload that fails validation keeps the last good value and reports; it does not
  crash or apply half of it.
- Services: a panic in one request must not take down the process — `tower_http::catch_panic`
  (`CatchPanicLayer`), and keep `panic = "unwind"` there.

## Errors

- Default: `anyhow::Result` with `.context("failed to <verb> <object>")` at each boundary; print the
  chain once at the top with `{:#}`. (ripgrep, cargo, uv binaries.)
- A typed error (`thiserror` enum) only where a caller branches on the variant — retry, status code, a
  specific UI message. One enum per module or operation, holding only the errors that function can
  return, variants named by what failed: `ReadConfig { path, source }`, not `Io(io::Error)`. (aide
  `linux/src/api.rs` `ApiError` is the model; Jewson "Modular Errors", matklad on `io::Error`.)
- No `Result<_, String>` and no `map_err(|e| e.to_string())` across a function boundary: they drop the
  source chain and leave callers comparing strings. No `Box<dyn Error>` without `+ Send + Sync`.
- `Display`: lowercase, no trailing period, describes this layer only. The cause goes in `#[source]` /
  `#[from]` **or** in the message, never both — `#[error("io error: {0}")]` with `#[from]` prints it
  twice under anyhow. (copad-core `error.rs`.)
- Log an error once, where it is handled (top-level, middleware, UI); never log and return it.
- axum: one `AppError` implementing `IntoResponse` at the handler boundary. Bad input gets its own
  message; internal errors get a fixed body ("internal error") with the detail logged. Layers below
  the handler stay HTTP-free.

## Discarding results

`let _ = expr` and `expr.ok();` switch off the compiler's unused-`Result` warning for every type alike;
both are linted on new lines and need an `#[expect(.., reason = ..)]`.

- Never discard: writes, `flush`, `sync_all`, `shutdown`, a `Poll`, a child's `kill`/`wait`, anything
  persisted. Handle or propagate. (Cloudflare 2026 hyper bug: `let _ = poll_flush(..)` dropped
  `Pending`, the socket was shut down with data still buffered, and 200 responses were truncated with
  no error.)
- Fine with a reason: `send` to a receiver that may already be gone during shutdown, best-effort
  cleanup on an error path, test teardown.
- A silent fallback is a discard too: an out-of-range setting that becomes a default, a truncation, a
  partial parse. Report it. (review findings: `notify_command_after = 3601` → 10 s; partial paste
  marker truncated silently.)

## Numbers and text

- `as` between integer types only when it cannot lose information; otherwise `T::try_from(x)?` or
  `From`. Watch signed/unsigned and 64→32. (Retry-After `u64` → `i64` went negative and skipped the
  backoff; RUSTSEC-2024-0365: a >4 GiB length wrapped in the Postgres wire prefix in diesel/sqlx.)
- Lengths, sizes, counters, offsets, backoff and anything derived from input: `checked_*` or
  `saturating_*`. Release builds keep `overflow-checks = true`, so a wrap that slips through panics
  instead of corrupting state. (review: `revision + 1` at `u64::MAX`; rustls-webpki underflow.)
- Never slice `&s[a..b]` with offsets that did not come from that same string's char boundaries.
  Prefer `split_once`, `strip_prefix`, `char_indices`, `str::get(a..b)`; reject non-ASCII early where
  the format is ASCII. Width on screen is `unicode-width`, not `chars().count()`. Streams of bytes that
  carry UTF-8 are split only at char boundaries. (review: byte slicing in `copad-mux-proto`, `가`
  split across paste frames; copad overlays counted chars for Korean; RUSTSEC-2026-0199.)

## Bounded resources

Every buffer, queue, channel and read-to-end fed by the network, a child process, a file or a plugin
has an explicit limit, and hitting it is an error, not a silent truncation. Allocate from a length
prefix only after checking it against that limit. (copad `MAX_REPLY_BYTES`; review: unbounded
clipboard queue, plugin ids, 1 MiB git output truncated silently; h2 patched the same unbounded-queue
shape three times.)

## Child processes

- Pipe only what you read, and read stdout and stderr concurrently with waiting: `output()` /
  `wait_with_output()`, or reader threads/tasks. Never `wait()`/`try_wait()` first and read afterwards
  — a child that writes more than the pipe buffer (~64 KiB) blocks forever. (copad `171908d` fleet
  timeouts, then the same bug again in `compactgate.rs`.)
- `std::process::Child` has no `Drop`: a dropped handle neither kills nor reaps. Own children through
  a guard that kills and waits on drop, or tokio's `kill_on_drop(true)` plus an explicit `wait`.
- Untrusted arguments never go to `.bat`/`.cmd` on Windows (CVE-2024-24576).

## Filesystem

Writes into shared, temp or user-controlled directories do not follow symlinks: create with
`create_new`/`O_NOFOLLOW`, write to a temp file in the same directory and rename. Checking a path and
then using it is a race; check the opened handle instead. (review: tabd sidecar and lock writes
followed symlinks; CVE-2022-21658 `remove_dir_all`.)

## Async and locks

- No lock guard (std or `parking_lot`) across `.await`; copy what you need and drop the guard. Never
  `block_on` inside the runtime.
- Bind a value out of a locked scrutinee before branching: in edition 2021 `if let Some(x) =
  map.read().get(k) { .. } else { .. }` keeps the lock through the `else`. (Fly.io proxy deadlock.)
- CPU work or blocking IO goes to `spawn_blocking`.
- Tasks are owned: `JoinSet` or an abort-on-drop handle, so dropping the owner stops them. (review:
  `TransportTasks` without abort-on-drop.)
- Inside `select!` or `timeout`, every branch must be cancel-safe: no half-done `send`, `lock`, or
  partial read that is lost when another branch wins — `reserve()` then send, keep progress in state
  outside the future. Never poll a started future through `&mut fut` in a `select!` loop while other
  branches `.await`: it can hold a lock or channel slot without being polled (Oxide "futurelock",
  RFD 400/609). Spawn it and select on the handle.
- Ordering between threads and tasks is stated, not assumed: when one side resets or hands off state,
  the other must be stopped or fenced first. (review: reset captured on the producer thread while the
  worker still wrote; `HostReady` raced render registration.)

## Structure

- Free functions taking `&str`/`&[T]`; own data only where it is stored or sent to another task.
  `.clone()` to satisfy the borrow checker is a sign to restructure first.
- Tests next to the code (`#[cfg(test)] mod tests` or a sibling `__tests__/` module); integration
  tests in `tests/` only for the public surface.
- `unsafe` needs a `// SAFETY:` line stating the invariant the caller upholds.

See also: `220-error-handling.md`, `910-anti-patterns.md`.
