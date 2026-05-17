# Security Policy

Thank you for taking the time to report security issues responsibly.

## Supported versions

`ado-gh-sync` is in a v0.x series. Active development happens on `main`,
and patches land in the next tagged release. There is no separate LTS
branch.

| Version | Supported |
|---------|-----------|
| 0.x (current) | Yes |
| < 0.x | n/a |

## Reporting a vulnerability

Please **do not open a public GitHub issue** for suspected
vulnerabilities. Use one of the private channels below:

1. **GitHub Security Advisory (preferred):** open a private advisory at
   `https://github.com/evtapps/azure-devops-github-bidirectional-sync/security/advisories/new`.
   This keeps the discussion private until a fix is ready and gives us
   a structured workflow for coordinating a CVE if applicable.
2. **Email:** `oss@evtit.com` — a project-scoped alias monitored by the
   maintainers. Prefer the Security Advisory above when possible; email
   is offered as a fallback for reporters who cannot use the GitHub
   advisory flow.

You should receive an initial acknowledgement within 5 business days.
We follow a 90-day coordinated disclosure window; critical issues
(authentication bypass, remote code execution) may shorten or extend
the window by mutual agreement.

When reporting, please include:

- A description of the issue and the impact you observed or expect.
- The smallest reproduction you can share (logs, request payloads with
  any secrets redacted, version/commit information).
- Your suggested mitigation, if any.

## Threat model

`ado-gh-sync` is designed to run:

- behind an authenticated webhook ingress
  (HMAC-SHA256 for the GitHub endpoint, HTTP Basic for the Azure DevOps
  endpoint, with an optional shared-secret header),
- as a **single replica** with a private database (the
  `ReconcileWorker` does not implement leader election),
- with outbound access to `api.github.com` and `dev.azure.com`.

It is **not** designed to:

- accept anonymous traffic on the webhook endpoints,
- run as a multi-tenant SaaS,
- shard or scale horizontally across replicas.

Operators who need any of these properties should fork and harden
accordingly. The "Known weaknesses" section below enumerates the
classes of issue the current code base does not yet address.

## Known weaknesses (read before deploying)

[`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md) enumerates
every flaw and risk known to the maintainers, each one rooted in a
specific source-code location. The entries most relevant to a security
review are summarized here so you can find them quickly:

- **F-01 — Timing-side-channel on the Azure DevOps webhook Basic auth
  comparison.** The credential comparison must use a constant-time
  helper to avoid a remote credential-guessing oracle. See
  `docs/10-flaws-and-risks.md` for the exact line references and the
  recommended fix.
- **F-02 — Open inbound webhook when credentials are unset.** If
  `AZDO_WEBHOOK_USERNAME` and `AZDO_WEBHOOK_PASSWORD` are not configured
  the endpoint currently fails open. Operators MUST set both. A future
  release will fail closed at startup.
- **F-03 — Upstream API error bodies are reflected in 5xx responses.**
  Webhook callers can see fragments of internal API failures (URLs,
  partial payloads, error messages). Do not expose `/webhooks/*` to a
  shared log aggregator without scrubbing.
- **F-37 — Settings load at module import.** A misconfigured environment
  variable can crash the container before the structured logger binds,
  producing an unstructured stderr traceback rather than a parseable
  failure event. This is an operational issue, not a vulnerability, but
  it can mask misconfigured secrets in noisy ways.

Other entries in `docs/10-flaws-and-risks.md` cover correctness,
scalability, observability, and architectural risks; if you're doing a
security review, scan the whole document.

## Disclosure timeline (template)

Once an advisory is opened we aim for:

1. **Day 0** — report received and acknowledged.
2. **Day 1–5** — triage and confirmation (or request for more
   information).
3. **Day 6–30** — fix developed on a private branch; reporter is invited
   to validate the patch.
4. **Day 31–90** — coordinated release with an entry in
   [`CHANGELOG.md`](CHANGELOG.md) under a `Security` heading and a
   credit line for the reporter (unless the reporter prefers to remain
   anonymous).

Critical issues may compress this timeline; low-impact issues may
extend it after agreement with the reporter.

## Credit

We are happy to credit researchers in the release notes for the patch
that fixes the issue. Let us know how you would like to be credited
(handle, full name, organization, or remain anonymous) when you file
the report.
