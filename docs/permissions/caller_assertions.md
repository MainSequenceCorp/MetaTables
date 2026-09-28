# Inbound caller proof

The HTTP boundary verifies the signed caller assertion defined by Django
platform ADR-0046. Its purpose is to establish which User made an authenticated
request to this FastAPI release. The resulting User UID is an identity input to
MetaTables' **own** permission model; the assertion carries no MetaTables grant.

## Trust configuration

The release deployment supplies:

| Variable | Meaning |
| --- | --- |
| `APP_NAME` | Backend-owned exact ResourceRelease UID. |
| `MAINSEQUENCE_ORGANIZATION_ENVIRONMENT_UID` | Backend-owned Environment UID. |
| `MAINSEQUENCE_CALLER_ASSERTION_ISSUER` | Expected Django assertion issuer. |
| `MAINSEQUENCE_CALLER_ASSERTION_JWKS_URL` | HTTPS URL for Django `GET /fastapi/caller-keys/`. |

The last two values must be configured from the trusted Django deployment; they
are never read from a request. The verifier creates no assertion signing key.
It fetches only public keys and caches a verified key set for at most 60 seconds.
Unknown `kid` values trigger an immediate refresh. A failed refresh returns
`503`, with no stale-key fallback. Invalid, missing, expired, or wrong-target
proofs return `401`. Missing or invalid trusted configuration returns `503`.

## Request boundary

`api.app.auth.boundary.admit_request` is the reusable FastAPI route dependency.
In hosted mode it accepts only `X-MainSequence-Caller-Assertion` and verifies
RS256 signature, token type, exact claims, issuer, audience, canonical User,
release, and Environment UIDs, and the maximum 300-second lifetime. It never
uses `X-User-UID` to fill a missing proof. The assertion remains separate from
the workload credential used for outbound Django calls. Because it is bearer
material, handlers must not log or return its value.

In local mode, the API resolves the developer's authenticated SDK identity at
startup and `admit_request` uses that frozen identity only after loopback,
Host, token, and browser-origin checks. Protected routes use
`api.app.auth.boundary.trusted_actor_facts` to use the SDK Organization and
Environment scope and load current application-owned Team membership. No
membership or policy seed is required locally. Existing policy scope conflicts
and explicitly inactive catalog members deny access; table grants still apply.
See the [local runtime guide](../operations/local_runtime.md).

The focused tests in `tests/auth/test_caller_assertions.py` exercise the valid
proof, forged UID fallback, target and issuer mismatch, token expiry, key
rotation, signature tampering, missing trust configuration, and key-discovery
outage. A deployed gateway-to-runtime canary, including cold start, is still
required before protected data routes are enabled.
