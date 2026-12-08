# 220: Error Handling Patterns

**Category:** QUALITY & PERFORMANCE (200-299)
**Last Updated:** 2025-12-04

---

## Purpose

Error handling philosophy, custom errors vs generic, recovery vs fail-fast.

---

## TypeScript Error Handling

See extracted patterns from 100-typescript-patterns.md and decision framework (020-decision-framework.md Q3, Q4).

### Go-Style Tuple Destructuring

```typescript
const [error, data] = await to(asyncOperation());
if (error) {
    console.error(error);
    return;
}
// use data safely
```

### Early Returns

```typescript
if (!isValid) {
    return;
}
```

### Custom Error Classes

**Create when:** Different errors need different handling
**Reality:** Not very common - most cases use standard Error

```typescript
// Only when truly needed
class ValidationError extends Error { }
class NetworkError extends Error { }

// Default
throw new Error("Descriptive message");
```

### Recovery vs Fail-Fast

**Default strategy:** Retry/recover (optimistic approach)

**Fail-fast only for:**
- System-critical issues
- Data integrity violations

**Ignore/optimistic handling for:**
- Logging (non-essential operations)
- Errors very unlikely in production

Ignoring is a decision about *that* operation, stated where it happens — never a blanket habit. Writes,
flushes and persisted data are never ignored.

## Rust Error Handling

```rust
pub async fn fetch_data(url: &str) -> anyhow::Result<Data> {
    let response = reqwest::get(url).await.context("failed to request data")?;
    response.json().await.context("failed to decode data")
}

#[expect(clippy::let_underscore_must_use, reason = "the UI may have closed; nothing to notify")]
let _ = ui_tx.send(Event::Done);
```

Full rules (anyhow vs typed errors, `Display`/`source`, axum, what may be discarded):
`110-rust-patterns.md`.

---

See also:
- `100-typescript-patterns.md` - TypeScript error patterns
- `110-rust-patterns.md` - Rust error patterns
- `020-decision-framework.md` - Q3, Q4 for decisions