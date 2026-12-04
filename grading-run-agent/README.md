# Standalone RELATE grading runner agent

Linux, **Python >= 3.12**, and **uv**. `agent.py` is a standalone PEP 723
script declaring `pydantic~=2.13`; `uv run --script` manages its Python version
and dependencies. No Django, Python Podman SDK, web framework, or project
installation is required. This directory is independently deployable.

The shared `relate_grading_protocol` Python package lives alongside `agent.py`
in `grading-run-agent/relate_grading_protocol/`. Both the standalone agent and
RELATE's client import it as `relate_grading_protocol`: the agent finds the
sibling package directly, while RELATE's wheel installs it as a top-level
package. Editable RELATE installs expose both the repository root and
`grading-run-agent/` as import paths. The package covers only the
client/agent transport; the grading request and response documents are opaque
to the agent. **Deploy the whole `grading-run-agent/`
directory, including `relate_grading_protocol/`, not just `agent.py`.** Keep the
agent script and shared package from the same revision.

Use a recent rootless Podman with cgroup v2 resource delegation (target Podman
5.x). The agent invokes the local CLI, not a privileged daemon or remote API.

```sh
uv run --script grading-run-agent/agent.py --config /absolute/path/config.json
```

## Deployment and trust boundary

1. Provision a **dedicated unprivileged OS user**, subordinate UID/GID ranges,
   rootless Podman, cgroup v2 delegation, and sufficient local storage. Do not
   share this user's Podman store or credentials with interactive workloads or
   another agent. Run `podman info --format=json` as that user and check rootless
   mode and graphRoot. Startup rejects UID 0, non-rootless Podman, and hosts
   without cgroup v2 plus delegated CPU, memory, and PID controllers. Remote
   Podman mode is explicitly disabled.
2. Copy `config.example.json`, replacing paths and bind address.
   All nonempty file paths and the Podman executable must be absolute. `state_dir` is
   created mode 0700 or must already be owned by the service user with that mode.
   The CLI sets umask 0077. Protect the configuration and TLS private key too.
   Configuration rejects unknown keys, invalid bounds, and non-finite numbers.
   **Also create an empty `~/.config/containers/mounts.conf`** for this dedicated
   user (or `$XDG_CONFIG_HOME/containers/mounts.conf` when that variable is set).
   Startup refuses to run without this explicit empty rootless override, because
   distribution-wide Podman defaults can otherwise inject host subscription
   secrets even without `--volume` or `--secret` flags. Blank lines/comments are
   allowed. Keep it empty for the service's lifetime. The agent writes its own
   `podman-override.conf` in state_dir and supplies `CONTAINERS_CONF_OVERRIDE` to
   disable default configured volumes/devices/environment and OCI hooks as well.
   Each cleared array explicitly uses `[{append=false}]`, **not** `[]`: the local
   `containers.conf(5)` documentation states that an inherited `{append=true}`
   persists across subsequent configuration files until explicitly reset. The
   generated override contains:

   ```toml
   [containers]
   volumes = [{append=false}]
   devices = [{append=false}]
   env = [{append=false}]
   env_host = false
   http_proxy = false
   [engine]
   hooks_dir = [{append=false}]
   ```

   Review
   system/user Podman settings; never enable additional config injection for this
   account while the service runs.
3. For normal TLS mode (the default), provision a server certificate with the
   hostname clients will verify in its
   SAN and the serverAuth EKU. Provision client certificates with clientAuth EKU,
   issued by a **dedicated private client CA**. Set `client_ca` to that CA's PEM
   trust bundle, not the OS trust store. The CA signing key never belongs on this
   host. TLS mode requires nonempty absolute `client_ca`, `server_cert`, and
   `server_key` paths, uses TLS >= 1.2 and `CERT_REQUIRED`, and has no anonymous
   or bearer-token fallback. The only plaintext exception is the explicit
   localhost-only testing mode below. All certificates trusted by this
   CA have identical authorization. Do not issue certificates to students.
   Clients must independently use `CERT_REQUIRED`, trust the dedicated server CA,
   and perform hostname verification. Server and client CAs can be distinct.
4. Install the sample **systemd user** unit in
   `~/.config/systemd/user/relate-grading-agent.service`; adjust the uv executable
   path (the sample uses `%h/.local/bin/uv`) and checkout paths. Install uv for
   the dedicated account. Enable lingering for that account through your
   administrator if service is to survive logout. Then:

   ```sh
   systemctl --user daemon-reload
   systemctl --user enable --now relate-grading-agent
   journalctl --user -u relate-grading-agent
   ```

   The sample assumes the checkout is `~/relate` and config is
   `~/.config/relate-grading-agent/config.json`. Do not add `NoNewPrivileges=yes`
   or namespace restrictions to the agent unit: rootless Podman's UID/GID helpers
   need them. Containers themselves always get no-new-privileges. Do not disable
   SELinux or Podman's default seccomp profile. Resource enforcement must be
   verified on the deployed host; unsupported Podman flags fail the attempt,
   never trigger a weaker fallback.
5. Restrict inbound access with a firewall/private management network. Loopback
   is the default bind address; in TLS mode, configure an explicit IPv4 address
   to expose it. Plaintext testing must never be exposed remotely.
   Configure registry credentials with `podman login` as the service user if
   necessary. These credentials stay on the host and are not mounted in runners.
   Configure registry policy outside the agent, including signature verification
   if required. Pulls require registry network access; runner containers do not.
6. Size `(capacity + warm_image_count) * memory` when warming is enabled,
   CPU, PID/task budgets, transient container/tmpfs
   storage, pull expansion, and result storage for the host. Set byte/inode
   thresholds to suit the **actual graphRoot and state-dir filesystems**. Values
   must satisfy `critical < low < high`. Reserve disk headroom outside this
   application (quotas/separate filesystem/monitoring). The same thresholds are
   applied to both filesystems. Rootless runRoot is usually tmpfs and does not
   use these multi-GB disk thresholds.

A stdlib client configuration, without disabling hostname checks:

```python
import ssl
from http.client import HTTPSConnection

ctx = ssl.create_default_context(cafile="server-ca.pem")
ctx.minimum_version = ssl.TLSVersion.TLSv1_2
ctx.verify_mode = ssl.CERT_REQUIRED
ctx.load_cert_chain("client.pem", "client.key")
conn = HTTPSConnection("runner.example.edu", 9443, context=ctx, timeout=15)
conn.request("GET", "/v1/status")
response = conn.getresponse()
assert response.status == 200
print(response.read())
```

Keep server/client private keys out of runner images, requests, and logs. TLS
identity is the authorization boundary in normal TLS mode: a trusted client can
submit code and
consume configured capacity. Rootless containers are defense in depth, **not a
VM-grade isolation boundary for adversarial kernel exploits**. Consider a
separate host/VM for untrusted grading, and keep the host/kernel/Podman patched.
Only trusted, reviewed grader images should be authorized by the frontend.

### Image authorization and configuration migration

Image authorization is centralized in Django's `RELATE_GRADING_ALLOWED_IMAGES`
setting, a list of wildcard patterns matched with Python's `fnmatchcase` against
the **entire image reference**, case-sensitively. An unset or empty list denies
all images. Patterns are not repository-prefix rules: `*` can match `/` as well
as other characters. Keep patterns narrow; immutable digest references are
recommended rather than mutable tags. An exact reviewed digest is the narrowest
policy. For example, in Django settings (not the agent JSON):

```python
RELATE_GRADING_ALLOWED_IMAGES = [
    "registry.example.edu/relate/graders/python@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    # If all digests in this reviewed repository are trusted:
    "registry.example.edu/relate/graders/rust@sha256:*",
]
```

The agent trusts the authenticated RELATE frontend to enforce this policy for
both run and prepare requests. It only checks image-reference syntax, requiring
fully qualified references; it does not apply an image allowlist or require a
digest. A tag reference may therefore pass agent validation even when Django's
policy rejects it. Restrict client certificates to trusted frontends: a directly
authenticated client can bypass Django's image policy.

**Configuration migration:** remove `allowed_images`,
`require_digest`, and `warm_image` from agent JSON; these old keys are rejected,
not ignored. Move image authorization into `RELATE_GRADING_ALLOWED_IMAGES`,
converting old repository-prefix entries into explicit full-reference patterns
rather than copying them unchanged. Replace any fixed `warm_image` selection
with the recent-image behavior below; retain `warm_enabled` and use
`warm_image_count` (default `1`) to size the reserve. Deploy these configurations
with the matching agent/frontend changes; this documentation update alone does
not implement them.

### Localhost-only plaintext testing

For local testing only, set `insecure_localhost: true` (default: `false`). This
switch disables TLS and client authentication, not merely certificate checks.
`host` must be exactly `localhost`, `127.0.0.1`, or `::1`; other IPs (including
other loopback spellings), wildcard binds, aliases, and local-looking DNS names
are rejected. `localhost` binds numerically to `127.0.0.1` without DNS resolution;
`::1` uses an IPv6 socket. Plaintext peers must also have a loopback IP address.
`client_ca`, `server_cert`, and `server_key` may be omitted or empty only in this
mode; any supplied nonempty paths must still be absolute.

**Every local user can submit grading work and consume capacity.** Use only on a
trusted development machine. Do not expose this listener through public port
forwards, tunnels, or reverse proxies. A loopback bind does not make such
forwarding safe. The agent logs a warning on startup. Dedicated-user/rootless
Podman setup, resource limits, deadlines, connection/thread bounds, and all other
hardening remain required and unchanged. Django still enforces its image policy
for frontend requests, but direct local clients bypass it.

Minimal local agent configuration (adjust the paths):

```json
{
  "state_dir": "/home/grading/.local/state/relate-grading-agent",
  "insecure_localhost": true,
  "host": "127.0.0.1",
  "port": 9443
}
```

This uses the default `/usr/bin/podman` and the other defaults from
`config.example.json`. Test with `curl http://127.0.0.1:9443/v1/status`.

On the parent RELATE side, extend the existing grading settings (keep the image,
timeout, and other settings as appropriate):

```python
RELATE_GRADING_INSECURE_LOCALHOST = True
RELATE_GRADING_AGENTS = ["http://127.0.0.1:9443"]
```

The parent requires this explicit opt-in for HTTP and permits only exact
`localhost`, `127.0.0.1`, or `[::1]` URL hosts; it pins `localhost` connections to
`127.0.0.1`. Certificate settings may be omitted in this mode. Without the
opt-in, HTTPS with server verification and mutual TLS remains mandatory. Do not
reuse this local configuration for deployment.

## Exact HTTP protocol (v1)

All endpoints use HTTP/1.1 over mTLS HTTPS by default, or plaintext HTTP only in
the explicit localhost testing mode above. Responses are JSON with `Content-Length`,
`Cache-Control: no-store`, and `Connection: close`. There is one request per
connection, no streaming, chunking, or pipelining. Paths are exact; query strings
and trailing slashes are not supported. POST requires `Content-Type:
application/json` (optional parameters allowed) and a single decimal
`Content-Length`. JSON duplicate keys, trailing data, NaN/Infinity constants, and
non-object top-level values are rejected. Requests are bounded by
`max_request_bytes`. The absolute `http_timeout` covers handshake, headers, body,
and writing the response, including slow trickle clients. It does **not** govern
accepted grading work. HTTP connection saturation closes extra connections
without a TLS handshake or HTTP response; work-capacity saturation is HTTP 429.

### `GET /v1/status` — 200

```json
{"capacity":4,"running":2,"images":["registry.example.edu/relate/graders/python@sha256:..."],"draining":false}
```

* `capacity`: maximum simultaneously accepted nonterminal attempts.
* `running`: **preparing plus running** attempts, including final cleanup/result
  persistence. There is no additional unbounded work queue.
* `images`: sorted ready cached **references**, not IDs; excludes incomplete
  pulls and eviction reservations. An image can disappear after status is read.
* `draining`: true for explicit shutdown, low-storage hysteresis, or a latched
  cleanup/persistence/maintenance failure. Existing-ID retries remain usable.
  Storage recovery clears storage-only draining automatically. Latched failures
  require operator inspection and restart. Status itself does not reserve a slot.

### `POST /v1/runs` — 202

Required top-level keys are `attempt_id`, `image`, `timeout`, and `request`.
`preparation_timeout` is optional; no other keys are accepted:

```json
{
  "attempt_id":"03fd741c-eafb-43ed-8ea0-7ef28969dd77",
  "image":"registry.example.edu/relate/graders/python@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "timeout":30.0,
  "preparation_timeout":60.0,
  "request":{"user_code":"print(42)"}
}
```

`attempt_id` must parse as a UUID (normalized to canonical lowercase form).
The two time allowances are **independent**, measured with monotonic clocks:

* `preparation_timeout`: finite nonnegative JSON seconds, not a boolean, at most
  the configured `pull_timeout`. If omitted, it defaults to `pull_timeout`.
  A positive preparation deadline starts at durable admission, before scheduling
  the run worker, and covers scheduling, waiting for eviction/pull capacity,
  pulling, and resolving the ready image ID. Expiry starts **no container** and
  returns `state="failed"` with `result.result="uncaught_error"`: infrastructure
  failure, **not** a student timeout. Expiry does not cancel a shared pull; that
  pull may continue for other attempts/prewarming, bounded by its own
  `pull_timeout` from the pull worker's start.
* `preparation_timeout: 0`: cache-only. A single ready-cache lookup is allowed,
  including its local scheduling/SQLite housekeeping; there is no waiting for
  eviction or an in-flight pull, and no pull is started. If not already ready,
  the attempt fails with `uncaught_error`. This special case does not require an
  impossible zero-duration database lookup.
* `timeout`: finite positive JSON **execution seconds**, not a boolean, at most
  `max_timeout`. Once the ready image ID is resolved, a **new execution deadline**
  is set to `monotonic_now + timeout`, before the running-state update and
  `podman run`. Container startup and stdin/stdout transport consume this budget.
  Execution expiry force-cleans the container and returns `state="failed"` with
  `result.result="timeout"`.

Unused preparation time is **never added to execution**, and time spent
preparing never subtracts from the execution allowance. For example,
`timeout=30, preparation_timeout=60` allows up to 60 seconds preparing, followed
by at most 30 seconds of startup/execution, even when preparation finished
immediately. **Clients must send the actual run timeout, not
`run_timeout + preparation_timeout`, in `timeout`.** Polling/transport deadlines
should accommodate the sum of the two phases **plus cleanup/result-persistence
slack**. Cleanup can add bounded CLI time before a terminal result is committed;
normal scheduling and OS/I/O limitations described below still apply. Prewarming
avoids occupying execution capacity during a cold pull.

`request` is a RunRequest JSON object, forwarded intact to the runner; this
standalone service intentionally does not duplicate Django's evolving RunRequest
field validation. The whole document must be serializable as finite JSON.

Response:

```json
{"attempt_id":"03fd741c-eafb-43ed-8ea0-7ef28969dd77","state":"preparing"}
```

For retained duplicate IDs, the response is still 202, with current state,
including `completed`/`failed`. Canonical SHA-256 payload hashing covers all
supplied fields, including `preparation_timeout` when present. Object-key order,
whitespace, UUID formatting, and integral-vs-float representations of either
time allowance do not change identity. Other request values must match their
canonical JSON representation (`request` numeric `1` vs `1.0` is not normalized).
Omitting `preparation_timeout` and explicitly supplying its default are distinct
payloads. Four-field request hashes remain compatible with retained records from
the earlier agent version; adding the fifth field to a retained request changes
its hash. A different hash returns **409**, never reruns the attempt.
Duplicates are recognized even while full, draining, or after restart.
Acceptance is committed with SQLite `synchronous=FULL` **before** returning 202.
A disconnected/slow client never cancels an admitted attempt. If the response is
lost, retry the **same** ID and payload, then poll. 202 is not proof of execution
success; do not interpret it as a grade.

### `GET /v1/runs/<uuid>` — 200 / 404

Nonterminal:

```json
{"state":"preparing"}
```

or `{"state":"running"}`. Terminal:

```json
{"state":"completed","result":{"result":"success","points":1.0,"feedback":[]}}
```

```json
{"state":"failed","result":{"result":"timeout","message":"execution deadline exceeded"}}
```

`completed` means a zero-exit runner returned exactly one JSON object, **not**
that student code succeeded. Student errors and runner-reported timeouts can
therefore be `completed`. Infrastructure errors, invalid/oversized output, pull
failure, agent restart, forced cancellation, and agent-enforced deadlines are
`failed`. Every persisted terminal record has a `result` object. Preparation
expiry/cache-only misses return, for example:

```json
{"state":"failed","result":{"result":"uncaught_error","message":"image preparation deadline exceeded"}}
```

Agent-generated results use `uncaught_error` for preparation expiry/cache-only
misses, `timeout` for execution expiry, and `unknown_error` for other
infrastructure failures, with `message`. They do not invent points or pass
infrastructure failures off as correct grades.

The agent relays that object unchanged and does not validate its fields; RELATE
validates it against `RunResponse` in `course/page/code_run_backend.py` and
reports a malformed result as an error. RunResponse fields: required `result` is
one of `success`, `uncaught_error`, `setup_compile_error`, `setup_error`,
`test_compile_error`, `test_error`, `timeout`, `user_compile_error`,
`user_error`, `unknown_error`. Optional fields are nullable finite numeric
`points`; nullable strings `stdout`, `stderr`, `exec_host`, `traceback`,
`message`; string arrays `feedback`, `html`; and `figures` arrays of `[integer,
string, string]`. RELATE rejects unknown fields. Omitted optional fields remain
omitted. The agent does not render HTML or verify figure MIME types/base64, and
clients must treat runner content as untrusted.

404 means unknown ID **or expired/evicted result**. IDs are only deduplicated for
the retained local history; after eviction the same ID can execute again. Clients
must retain their authoritative attempt/result association and avoid resubmitting
an expired ID blindly. There is no distributed/exactly-once guarantee across
agents; retries must target the same instance until resolved.

### `POST /v1/images/prepare` — 202 (optional advisory prewarm)

Request: exactly `{"image":"<fully qualified reference>"}`. The frontend must
first authorize the full reference with `RELATE_GRADING_ALLOWED_IMAGES`; the
agent validates syntax only.

Response: `{"image":"<reference>","state":"preparing"}` or the same with
`"state":"ready"` if cached. This endpoint does **not** reserve a run slot.
At most `max_pulls` distinct image preparations run at once; another request for
an in-flight image shares that pull. A distinct image when full returns 429;
an image being evicted returns 503. Poll `GET /v1/status` for membership in
`images`. There is intentionally no durable prepare job ID or prepare-result
endpoint. Asynchronous failure is logged and leaves the image absent; a later
prepare request retries. No completion time or continued residency is promised.
The actual run always rechecks/reserves its image. Prefer digest references;
mutable tags, if authorized by Django, are cached until eviction and are **not**
refreshed by prepare. A client retry loop must have its own backoff and overall
deadline.

### Errors

Errors from these endpoints have `{"error":"description"}`, optionally with a
stable machine-readable `code`. The `error` text is diagnostic only; clients must
not use it for control flow. Availability rejections use these codes:

| HTTP status | Code | Meaning |
| --- | --- | --- |
| 503 | `agent_draining` | Agent is shutting down or draining |
| 503 | `storage_pressure` | Storage byte/inode thresholds prevent admission |
| 503 | `agent_unhealthy` | Local failure requires operator intervention |

For `POST /v1/runs`, these codes guarantee rejection **before durable
admission**, so the client may try another agent. An absent, malformed, or unknown
code on a 503 provides no such guarantee: poll the original agent instead of
risking duplicate execution. Deploy the agent before the updated client; older
agents' message-only 503 responses are conservatively treated as ambiguous by
the updated client.

Standard-library
HTTP parsing failures/unsupported methods can instead have an HTML error body;
TLS/connection-limit/deadline failures may have no HTTP response.

| Status | Meaning |
| --- | --- |
| 400 | Invalid JSON/schema/UUID/timeout or malformed/unqualified image reference |
| 404 | Unknown endpoint or missing/expired attempt |
| 409 | Existing attempt ID with a different payload |
| 411 | Missing, duplicated, or invalid Content-Length |
| 413 | Request exceeds byte limit |
| 415 | Content-Type is not application/json |
| 417 | Expect: 100-continue is unsupported |
| 429 | All run slots or distinct pull slots occupied |
| 503 | Draining, storage/cleanup pressure, eviction conflict, local failure |

429 and 503 carry `Retry-After: 5`. Malformed or unqualified image references
fail synchronously with 400. Image authorization failures are rejected by Django
before contacting the agent, not by these endpoints. A syntactically valid image
that does not exist, fails registry authentication, or has an invalid runtime
fails **asynchronously** after 202. Retained duplicate requests are checked
against their saved hashes and do not launch any new work.

## Container contract and hardening

The image must provide a user named `runcode` and an executable
`/opt/runcode/runcode` (with an absolute interpreter/shebang usable without PATH).
The effective entrypoint takes **no arguments**, for both cold and warm execution:

```text
/opt/runcode/runcode
```

After imports, always emit and flush the exact ASCII bytes
`RELATE-RUNCODE-READY\n` on protocol stdout, **before reading any request input**.
Then read one UTF-8/ASCII JSON RunRequest from stdin **through EOF**, write exactly
one UTF-8 JSON RunResponse to stdout, and exit zero. No other stdout is permitted
before the marker or while waiting for input. The agent consumes only the marker,
not part of the eventual response. This container protocol is an integration
requirement implemented outside this directory.

The agent closes stdin after the JSON bytes; no newline is promised.
Extra stdout text beyond the readiness marker and response, multiple documents,
non-finite values, invalid UTF-8 or a nonzero exit fails the attempt. Stderr is
concurrently drained and counts toward the aggregate output bound, but is not
stored or returned. Put intended student stdout/stderr inside RunResponse.

### Single-use warm-container reserve

By default, `warm_enabled: true` maintains one single-use pre-started container
for each of the last `warm_image_count` distinct admitted or prepared image
references, tracked in least-recently-used (LRU) order. `warm_image_count` must be
a positive integer (not a boolean) and defaults to `1`. With a value of `N`, the
agent keeps at most **N total starting or idle reserves**, at most one per target
image; it does not keep N reserves per image. A dedicated background worker starts
foreground `podman run -i` with stdin/stdout/stderr pipes and waits for readiness **without
sending a request or closing stdin**. Warm containers use the same no-arguments
`/opt/runcode/runcode` entrypoint and mandatory readiness handshake described
above; there is no separate warm-container protocol.

Admission or preparation refreshes that image reference's LRU position; another
use of the same reference does not consume another target slot. A new distinct
reference beyond the last N displaces the least-recently-used target and cancels
its starting/idle reserve. On restart, the latest N persisted cached references
are restored as targets, using persisted last-used order. With fewer than N known
images, only those images are targeted; with none, the worker waits. There is no
fixed startup-image setting and no agent-side authorization filter.
Preparation/admission and checkout signal the background worker immediately;
they never wait for a warm container. Image preparation uses the existing bounded
single-flight pull pool. Replacement/startup must respect the total N
starting/idle bound, including while displaced reserves are being cleaned up.
Builds are serialized. Retries use per-image exponential backoff from 0.25
seconds, capped at 30 seconds, reset for a new target; a failing image does not
impose its backoff on the other targets.

Only a ready, live, unexpired process with the same image reference **and**
immutable image ID is atomically checked out. Every checked-out container serves
**exactly one job**, then is explicitly removed; it is never returned to the
reserve. Checkout immediately requests a replacement, even while the job is
running. No student input is persisted or supplied to an unused reserve. Cold
execution remains unchanged for mismatches or an unavailable reserve. Early
exits, malformed readiness, and startup timeouts are logged
and retried, without disabling cold execution. Cleanup failure, unlike startup
failure, disables admission pending operator inspection/restart.

`warm_startup_timeout` (default 30 seconds) bounds readiness after spawning;
`warm_idle_timeout` (default 300 seconds) bounds the ready reserve's unused
lifetime. Both must be finite and positive. Startup/idle stderr is discarded
with a cumulative `command_output_bytes` limit; unexpected idle stdout or closed
pipes invalidates the reserve. Between builds, the worker checks health/expiry
roughly every 0.1 seconds; checkout always rechecks immediately. Execution uses the same bounded,
concurrent pipe drain as cold execution, including already-drained stderr in
its aggregate `max_output_bytes` count. A **fresh execution timeout starts at
checkout**: imports/idle time cannot consume it. The native Podman timeout covers
startup + idle TTL + `max_timeout` + `command_timeout` + 5 seconds of slack,
rounded up, so an idle reserve cannot shorten a later job's execution allowance.

Budget resources for **`capacity + warm_image_count` containers**, each with the
configured memory/CPU/PID/tmpfs limits. Execution/admission capacity is separate:
starting or idle reserves do **not** occupy admission slots or appear in
`running`. A checked-out container belongs to its admitted job, not the idle
reserve count, so its replacement can start while that job runs. The HTTP status
schema is unchanged.
Image pins protect warming preparation, startup and idle time; checkout releases
the reserve pin only while an accepted job's pin already covers it through final
cleanup. Pins include aliases for eviction protection. Draining, storage
pressure, unhealthy state and shutdown cancel starting/idle reserves and release
their pins only after cleanup. The same persistent instance label covers warm
orphans after a crash. Set `warm_enabled: false` to disable all warm reserves.

This is a best-effort reserve, not a promise of zero startup latency: checkout,
TTL expiry, target changes and failures leave a refill window, and unsupported
images will continue to execute cold.

### Important: host isolation is not grading-result integrity

**The agent does not establish an integrity boundary between student code and
trusted tests/grader code running in the same Python process.** They share an
address space, privileges, interpreter state, and file descriptors. The bundled
runner keeps the protocol on a separate non-inherited descriptor and suppresses
native writes to fd 1, so ordinary raw writes cannot corrupt the protocol and
an early process exit without a result fails grading. This is not a security
boundary: Python introspection and descriptor manipulation can still attack
same-process tests or forge results. Custom runners that merely redirect
`sys.stdout` also expose their protocol directly to raw fd 1 writes. The agent
cannot distinguish a forged single JSON document from a legitimate response.

Treat the stdio result as **untrusted same-process output**, not an authenticated
attestation that trusted tests ran correctly. mTLS authenticates the client and
agent transport, not the producer of bytes inside the container. A reviewed,
immutable image and rootless resource/namespace restrictions protect the host
and constrain execution; they do not protect test logic or results from student
code sharing the grader process. Runner-level FD suppression/capture can mitigate
raw output interference, but the agent does not attest that mitigation and it is
not a strong same-process integrity boundary. Adversarial grading integrity
requires a separate isolation/trust design; that redesign is outside this agent's
scope.

Containers run by **inspected immutable image ID**, even when Django authorizes
mutable tag references. Flags include:

* `--network=none --cap-drop=all --security-opt=no-new-privileges`
* `--cgroups=enabled --cgroupns=private --privileged=false`
* `--memory <memory> --memory-swap <same memory> --pids-limit <pids_limit>
  --cpus <cpus>` (no extra swap allowance)
* `--pull=never --log-driver=none --user runcode --read-only`
* `--read-only-tmpfs=false --ulimit core=0:0`: disable automatic writable
  `/run`/`/var/tmp` tmpfs additions and container core dumps
* private IPC/PID/UTS; writable `/tmp` is a 64 MiB `nosuid,nodev` tmpfs;
  working directory `/tmp`; Podman's standard ephemeral device/shm mounts remain
* `--http-proxy=false --env-host=false --unsetenv-all --image-volume=ignore`:
  no host proxy
  environment, inherited image environment/secrets, or image-declared volumes
* no host bind mounts, named volumes, device passthrough, secrets, published
  ports, or Podman socket; no shell interpolation
* Podman `--timeout` (rounded up from the remaining **execution** budget) is a
  coarse crash-safety fallback; the independent agent monotonic execution
  deadline enforces fractional seconds without adding preparation time.
  Named/labeled containers are explicitly force-removed
  before releasing the attempt slot

Images must work with read-only rootfs and **no image environment**. Put required
settings in the runner executable, use absolute paths, and write transient data
only to tmpfs. Containers must exit themselves after the single response; merely
printing JSON while staying alive eventually times out. No fallback weakens
these restrictions for incompatible images. CPU quota is a rate limit, not a
CPU-seconds deadline. Rootless per-container memory/PID/CPU enforcement requires
proper host cgroup support.

The subprocess driver uses nonblocking selectors for simultaneous stdin writes
and stdout/stderr draining. It never uses unbounded `communicate()` or writes all
stdin before reading stdout. Aggregate output is capped; deadlines kill the CLI
process group, followed by bounded `podman rm --force --time=0`. Podman's own
container timeout remains useful if the agent or CLI dies. Nonzero CLI exits are
checked against the monotonic execution deadline after `wait()` and again when
handled by the run worker: a native timeout observed at/after that deadline is
reported as `timeout`, not a generic exit failure. An early nonzero exit remains
an infrastructure error; exit status 137 alone does **not** prove timeout (it can
also represent OOM, another kill, or a deliberate student exit). Shutdown retains
infrastructure-failure precedence. Failed cleanup latches draining rather than
accepting more work with potentially live orphaned code.

## Durability, boundedness, storage maintenance

* One process owns a mode-0700 state directory, protected by an advisory flock.
  SQLite WAL/FULL stores payload hashes, states, terminal JSON, image references,
  ownership intent, immutable image IDs, last-used times, and a persistent
  instance UUID. Do not delete, copy live, or share that directory. Back up using
  SQLite's supported backup mechanisms, not an isolated copy of the DB file.
* At startup the agent enumerates/removes **only** containers carrying its exact
  `org.relate.grading-agent.instance=<persistent UUID>` label. Cleanup failure
  aborts startup. Nonterminal saved attempts become failed with an
  `unknown_error`, never automatically replayed. A crash between execution and
  result commit is inherently ambiguous and becomes a failure, not a second run.
* Cache rows are reconciled against actual images at startup. Download ownership
  intent is durable before pulling, so a crash after a successful pull can be
  recovered. References already present before preparation may be used but are
  not marked agent-owned for deletion. Podman's underlying image/alias removal
  semantics still apply, as described below.
  Exclusive use of this user's storage is essential: external retagging/removal
  during operation is unsupported; a missing image fails execution rather than
  triggering an unbounded/implicit pull.
* `max_results` bounds **all** run rows (must be >= capacity). Expired terminal
  records are deleted during maintenance/admission; oldest terminal records may
  be removed earlier to make space. Nonterminal records are never evicted.
  `retention_seconds` is a maximum maintenance target, not a guaranteed minimum.
  Result size is bounded by `max_output_bytes`; request payloads are not stored.
  SQLite reuses freed pages and WAL is periodically truncated; the DB file can
  retain its high-water size. Choose `max_results` with worst-case result size in
  mind. No automatic VACUUM competes with grading at low disk space.
* Image reservations cover accepted preparation through final execution cleanup.
  Pulls are single-flight per reference and independently capped/time-bounded.
  Image IDs shared by cached aliases are protected from eviction while reserved.
  Cache slots, including pull intents, are bounded by `max_images`. Before a new
  slot is claimed, the least-recently-used unreserved row is evicted. If all slots
  are pinned, preparation fails (an already accepted run gets a failed result).
  Choose `max_images >= capacity + max_pulls + warm_image_count` with working-set
  headroom when warm reserves are enabled.
  Removing an unmanaged row forgets it without removing its pre-existing image.
* Actual `statvfs` available bytes **and** inodes on graphRoot/state filesystems
  drive pressure, not `podman system df` estimates or the agent working directory.
  Either resource below low disables admission. Eviction continues until both
  resources exceed high on both filesystems. Critical pressure also cancels
  active pulls and prevents starting another container; already running read-only
  containers remain subject to their own deadlines. Checking happens on
  admission/status/launch and periodically at `maintenance_interval`.
* Eviction only removes individual agent-managed, unreserved image references
  with `podman image rm --no-prune`, without force. There is **no broad prune**,
  layer prune, volume prune, or explicit removal requests for other users'
  containers/images. However, removing one reference can invalidate other aliases
  of the same image ID, especially digest aliases. Related cache entries are
  hidden/reserved throughout eviction. After the removal attempt, **every related
  reference is individually inspected**: the selected cache entry is evicted on
  successful removal, missing sibling references are deleted, and live sibling
  references retain their rows with freshly verified IDs. A changed live ID loses
  agent ownership rather than adopting an externally replaced image. Inspection
  failure is not treated as proof of absence; `podman image exists` status 1
  confirms absence, while storage/engine failures leave the row durably non-ready
  and latch draining until operator inspection/restart. Further eviction stops in
  this unhealthy state. Reconciliation also runs after a failed removal command,
  since that command may already have modified some aliases. Image removal and
  alias checks share one bounded `command_timeout` deadline.
  Pressure that cannot be relieved leaves the agent draining. Shared layers,
  failed/incomplete Podman downloads, external images, logs, or other filesystem
  users can consume space that this agent cannot safely reclaim. Repair such
  storage offline as an operator; do not add a blanket prune cron job.

Byte/inode checks are **not a hard disk quota** and cannot prevent a concurrent
pull or unrelated writer exhausting disk between samples. Use filesystem quotas
and isolated storage in addition to conservative thresholds and pull limits.
Disk/DB failure can prevent saving even a failure result; admission then fails
closed, and restart recovery marks remaining nonterminal attempts failed. Hardware
and filesystem durability ultimately bound SQLite guarantees. Podman and kernel
operations stuck in uninterruptible I/O cannot be forcibly bounded by Python.

SIGTERM/SIGINT stop new admission; after bounded HTTP workers finish, active work
is canceled and containers are removed. It is not a graceful "finish every job"
shutdown endpoint. Certificate/config changes require restarting the process.
An OS kill/power loss relies on Podman's timeout and the next startup's scoped
orphan cleanup; use the supplied systemd cgroup lifecycle as another safeguard.

## Validation and known integration boundary

```sh
uv run grading-run-agent/test_agent.py -v
.venv/bin/ruff check
.venv/bin/basedpyright grading-run-agent
```

The pytest suite declares its Python, pytest, and Pydantic requirements in
PEP 723 script metadata, so this command needs no project environment or Django.
Additional pytest arguments (such as `-k warm` or `-x`) are forwarded by the script.
The entry point ignores the parent project's pytest configuration and conftest
files. Case-by-case checks use pytest 9's built-in subtests support.

These files also pass the parent repository's Python 3.11 type-checking target
without importing `typing.override` or `typing_extensions`. The optional
explicit-override-decorator style diagnostic is disabled locally; override
signature compatibility is still checked. No type baseline or Python-version
override is needed.

Tests exercise the real SQLite scheduler through a fake Podman adapter, atomic
concurrent admission, dedup/conflicts, retention/restart, LRU reservations,
pressure, strict responses, real subprocess backpressure/output bounds/deadlines,
single-use warm readiness/checkout/refill through simulated runner subprocesses,
idle health/expiry, startup and execution bounds, warm image reservations/cleanup,
and real HTTPS/mTLS and localhost HTTP clients, including loopback-only config,
DNS-independent binding, IPv6, peer checks, and slow-client/connection bounds.
TLS fixtures use the `openssl` executable
(only tests need it; tests skip TLS cases when absent).

The tests do **not** claim to validate a real Podman installation, cgroup
resource delegation, registry authentication/signatures, SELinux behavior, or an
actual grader image. Before production, smoke-test all of these with the exact
host and image, including inspection for unexpected host mounts/environment,
timeout cleanup, a memory/PID bomb, a nonexistent
image, oversized output, restart during execution/pull, and real disk pressure.
No real Podman validation was available for the warm reserve; smoke-test the
no-arguments `/opt/runcode/runcode` contract, including its mandatory readiness
handshake, and native timeout/cleanup on the deployment host.
The frontend client, container protocol implementation, and
application-level handling of infrastructure errors are deliberately outside
this directory.
