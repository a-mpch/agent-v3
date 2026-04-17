# DeQuienes cassettes (synthetic)

These are *synthetic* fixtures — no real DeQuienes API responses have ever
been captured here. They are hand-written to exercise the retry + circuit-
breaker machinery in `DeQuienesClient`.

- `entity_ok.json` — minimal 200 response shape for `GET /entity/{rut}`.

Retry / circuit sequences are **not** stored as files. They are encoded
directly in the tests as `respx` response chains (one line per sequence),
because the behaviour under test is *ordering* of HTTP responses, not
their bodies. Keeping the sequences inline in the test file keeps the
retry logic legible and avoids a fixture-indirection layer that would
obscure what is being asserted.
