# Security Policy

Live Underwriter handles personal and financial data (names, dates of birth, income,
policy numbers, uploaded documents). This file explains what is protected, how, and —
just as important — what is **not**.

> **Status: reference prototype, not production-certified.** It ships with synthetic
> data only. Do not point it at real applicants without your own security review,
> TLS, a real database and legal/compliance sign-off.

## Reporting a vulnerability

Please use GitHub's **private vulnerability reporting** (Security tab → *Report a
vulnerability*) rather than a public issue. Include steps to reproduce and the version
(`GET /api/health` reports it).

## Threat model

| Threat | Control (v0.2) |
|---|---|
| Anyone on the network reads or approves cases | API keys with `analyst` / `reviewer` roles on every data route; constant-time comparison; failed-auth throttling; the server **refuses to start** unauthenticated on a non-loopback interface |
| Applicant data sent to a third party unknowingly | Local LLM by default. A remote endpoint is refused (falls back to rules) unless `LLM_ALLOW_REMOTE=true`; the active mode is shown in `/api/health` and the UI badge |
| Personal data reaching a hosted LLM | With a remote model, identifying values (names, emails, phones, SSNs, DOBs, addresses, policy/loan numbers) are replaced by random per-request tokens before sending and mapped back by exact token. **A single choke point (`llm.get_llm`) refuses any remote call whose text still contains an email, phone or SSN pattern.** Best-effort: see limitations |
| Prompt injection via transcript / documents | Input framed as untrusted data; **grounding check** drops any extracted value not actually present in the transcript; the LLM can only **raise** risk, never lower it; flagged cases can never auto-accept; model text is sanitised, length-capped and always sits behind a deterministic summary; applicant identity is not sent to the risk prompt |
| Malicious uploads (oversized, wrong type, PDF bombs) | Size caps enforced while streaming, extension **and** magic-byte checks, 50-page / 100k-char caps, server-chosen temp names, sanitised display filenames, encrypted PDFs refused, `pypdf` kept current |
| DoS / abuse | Per-caller rate limits (stricter on LLM-backed routes), body-size limits, bounded input schemas, LLM request timeout |
| Browser attacks (CSRF / XSS / clickjacking) | Header-based auth (no cookies), CORS allow-list with credentials off, CSP `default-src 'none'`, `nosniff`, `X-Frame-Options: DENY`, `no-store`; the React UI never uses `dangerouslySetInnerHTML`; the API key is held in `sessionStorage` only, never in the bundle |
| Silent tampering with the decision record | HMAC-SHA256 **chained audit ledger** (`GET /api/audit/verify`); reviewer identity is recorded on every approve/decline |
| Information leakage | Generic 500s with a request id, validation errors never echo submitted values, emails / phones / SSNs masked in logs, no names or dates of birth logged |
| Vulnerable dependencies / supply chain | `pip-audit` + `npm audit` + gitleaks in CI, Dependabot, GitHub Actions pinned to commit SHAs, read-only CI token |

## What the audit ledger does and does not guarantee

* **Detects** edits, deletions, insertions and re-ordering of recorded steps by anyone who
  can write the SQLite file but does not have `AUDIT_HMAC_KEY`.
* **Does not** stop someone who has the key from forging history, and cannot by itself
  reveal that the *last* rows were deleted. Keep the key off the database host (secret
  manager / environment) and periodically record the `head` value from
  `/api/audit/verify` somewhere append-only.

## Known limitations (be honest with your auditors)

* **No TLS.** Run behind a reverse proxy (Caddy, nginx, a cloud load balancer) for HTTPS.
  Rate limiting keys on the socket address, so behind a proxy configure it to forward
  correctly or limit at the proxy.
* **Rate limits are in-memory and per process.** Use a shared store or an edge limiter when
  running several workers.
* **SQLite, single node.** Fine for a demo; use a managed database for real workloads.
* **Static API keys.** There is no user management, SSO, key rotation UI or MFA. Rotate keys by
  changing `API_KEYS` and restarting.
* **Prompt-injection defence is layered, not absolute.** An LLM can still produce a misleading
  *rationale* (clearly labelled as an "analyst note") — it cannot change the decision rules.
* **Pseudonymization is best-effort, not a guarantee.** It recognises identifiers by pattern and
  learns names from the rule-based extractor and relationship phrases ("my wife Sarah", "Mr. Lee").
  A name the rules cannot recognise can still reach a hosted model, and free text (an occupation, a
  claim description) is sent as written. If that is unacceptable, keep the LLM local or in demo mode.
  With a remote model the underwriting *review* step uses rules only (nickname matching needs real names).
* **Compliance logic is illustrative, not legal advice.** Reg F calling hours (12 CFR 1006.6(b)(1)(i)) are
  evaluated in the **borrower's local time**: every time zone the borrower's state spans must be inside
  8:00–21:00; the state is only trusted from a `, XX 12345` address pattern; otherwise Eastern *and* Pacific
  must both be inside the window (Alaska/Hawaii are not covered by that fallback). The phone-frequency
  presumption (12 CFR 1006.14(b)(2), more than 7 calls in 7 days) is enforced, but the "no call within 7 days
  after a conversation" prong is **not**. Per-channel caps are configurable **house policy**, not law.
  SCRA is a keyword check, not a DMDC lookup. UDAAP is pattern-based.
* **Claims are decision *support*.** The workflow never denies a claim and only fast-tracks small, clean,
  covered ones (`CLAIMS_FAST_TRACK_LIMIT`, default $5,000); every other outcome, including each
  recommended denial, goes to a human reviewer. Loss/damage estimation is a size heuristic, not an adjuster.
* **Voice (STT/TTS) models** run locally but are third-party code with their own risks; they are
  an optional extra.
* **Docker is not provided yet** (planned): it could not be verified on the release machine.

## Known incident: a credential exists in public git history

Before v0.2, an LLM provider API key was committed in `backend/.env.example` and later
removed from the file. **Removing a secret from the latest commit does not remove it from
history** — anyone can still read it in older commits of this public repository.

* **The maintainer must revoke that key at the provider and issue a new one.** Until that is
  done, assume it is compromised. (This file will be updated once it is confirmed.)
* v0.2 deliberately does **not** rewrite public history: rotation fixes the actual risk, while a
  force-push would break every clone and fork.
* CI's secret scan covers commits made after the v0.2 baseline (`a11e058`), so this historical
  finding does not block builds. Test fixtures are allowlisted in `.gitleaks.toml`.
* Lesson applied: `.env.example` now contains only placeholders and every setting is commented out.

## Hardening checklist for a real deployment

1. `API_KEYS` with long random keys (`make key`), one per person; `AUDIT_HMAC_KEY` ≥ 32 chars.
2. `LLM_BASE_URL` pointing at a **local** model; leave `LLM_ALLOW_REMOTE` unset.
3. TLS in front; `CORS_ORIGINS` set to your real UI origin; `ENABLE_DOCS` unset.
4. Persist and back up the database and `data/audit.key` separately; restrict file permissions.
5. Ship logs somewhere access-controlled and set a retention period.
6. Run `make audit` and keep Dependabot PRs flowing.
