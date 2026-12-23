# `kube-blood` Roadmap & Architecture Plan

**Goal:** Bring `kube-blood` (`kube`) from its v0.1 foundation to **`kube-rs`-grade quality**, with the informer cache, discovery, auth, and streaming primitives needed to build a high-performance, Sofka-like Kubernetes TUI in Blood (`pkg/tui` + `pkg/fuzzy`).

---

## Guiding Principles

1. **Blood-native safety:** Keep streaming handles (`WatchStream<K>`, `LogStream`) as `linear struct`s so open connections cannot leak; keep I/O behind Blood's effect services (`http.Client`, `std.sys.Fs`, `std.sys.Env`, `std.sys.Clock`, `std.sys.Process`) for 100% deterministic testing.
2. **Generic object pipeline first:** Everything in `Api<K>` and `kube.runtime` (`Watcher<K>`, `Store<K>`, `Reflector`) works identically for typed resources (`Pod`, `Deployment`) and unstructured `DynamicObject`s (CRDs).
3. **Zero-flicker TUI performance:** Informer caches perform atomic swaps on relist and expose monotonic generation counters so UI layers only re-render on real state transitions.
4. **Quality gate on every phase:** `blood check`, `blood lint` (0 warnings), and `blood test` (all unit + mock-server tests passing, including fault injection).

---

## Current Baseline (v0.1.0 — Done)

- Core types & errors: `Status`, `Error`, `TypeMeta`, `ObjectMeta`, `OwnerReference`, `ListMeta`, `ObjectList<K>`, `ApiResource`, `Resource` trait.
- Query & patch params: RFC 3986 `url_encode`, `GetParams`, `ListParams`, `PostParams`, `PatchParams`, `Patch` (Apply/Merge/Strategic/Json), `DeleteParams` + `DeleteOptions`, `WatchParams`, `WatchEvent<K>`, `DeleteResult<K>`.
- Config loader: `Config.infer()`, `Config.incluster()`, `Config.from_kubeconfig_yaml()`, `Config.from_kubeconfig_file()`, `KubeTlsRoots` layer.
- Client & API: `Client`, `Api<K>` (`get`, `get_opt`, `get_with`, `list`, `create`, `replace`, `patch`, `delete`, `get_status`, `replace_status`, `patch_status`, `watch`), linear `WatchStream<K>`, `DynamicObject`.
- Built-in types: `kube.core.v1` (`Namespace`, `Pod`, `ConfigMap`, `Secret`, `Service`) and `kube.apps.v1` (`Deployment`).
- Test suite: 16 unit and in-process mock-server tests passing.

---

## Phase 1: Informer Runtime (`kube.runtime`) & Client Hardening (Done)

*Builds the core `kube-runtime` equivalent that a Sofka-style TUI runs on.*

### 1.1 `Client` Hardening
- **Read-only guardrail (`Config.read_only: bool`):** Reject all mutating HTTP verbs (`POST`, `PUT`, `PATCH`, `DELETE`) in `Client.build_request` / `Client.execute` with `Error.ReadOnly` (enables Sofka's `--readonly` and per-context safety).
- **Timeouts:** Wire `Config.timeout_ms` to `http.ClientRequest.timeout` for normal requests, while disabling total timeout on streaming calls (`watch`, `log_stream`).
- **Impersonation:** Support `Impersonate-User`, `Impersonate-Group`, and `Impersonate-Extra-*` headers on `Config`.

### 1.2 Local Cache (`Store<K>` & `Writer<K>`)
- **`ObjectRef`:** Canonical key `(namespace: Option<str>, name: str)` + `uid: Option<str>` derived from `Resource.meta()`.
- **`Store<K>` (thread-safe via `Shared<Mutex<...>>`):**
  - `get(ref)`, `get_by_name(ns, name)`, `state() -> Vec<K>`, `len()`, `is_empty()`.
  - **Monotonic `generation() -> u64`** incremented on every mutation or relist commit, allowing TUI views to skip redundant redraws.
  - **Atomic relist staging:** During `Init` -> `InitApply*` -> `InitDone`, objects accumulate in a staging map and swap atomically on `InitDone` so readers never see a half-empty cluster.
  - **Secondary lookups:** Filter/query by `namespace`, `owner_uid` (for owner-chain & incident views), and label key/value without hitting the API server.

### 1.3 Resilient `Watcher<K>` & `Reflector`
- **`WatcherEvent<K>`:** `Init`, `InitApply { object: K }`, `InitDone`, `Apply { object: K }`, `Delete { object: K }`.
- **State machine (`Watcher<K>`):**
  1. `InitialList`: Paginated `Api.list` using `limit` + `continue_token`, emitting `Init` -> `InitApply` -> `InitDone` and recording `list.metadata.resource_version`.
  2. `Watching`: Calls `Api.watch` from the last known `resourceVersion` with `allow_watch_bookmarks: true`.
  3. **Recovery:**
     - `WatchEvent.Bookmark` updates `resource_version` without triggering UI redraws.
     - `WatchEvent.Error` with `410 Gone` (`Expired`) resets RV and transitions cleanly back to `InitialList`.
     - Transient transport/5xx errors retry with exponential backoff + jitter (using `std.sys.Clock`, fully testable with a fake clock).
- **`Reflector`:** Connects `Watcher<K>` events directly into `Writer<K>` / `Store<K>`.

### 1.4 Phase 1 Tests
- Paginated multi-page initial list -> watch transition -> `Apply`/`Delete`/`Bookmark` -> `410 Gone` relist -> atomic `Store<K>` swap.
- Generation counter increments only on real state changes (not on bookmarks).
- `ReadOnly` client rejects `create`/`replace`/`patch`/`delete` without issuing network calls.
- Backoff progression on simulated transient errors.

---

## Phase 2: API Discovery, Multi-Context Kubeconfig & Exec Auth (Done)

*Enables dynamic CRD navigation, context switching, and real cloud clusters (EKS/GKE/AKS/OIDC).*

### 2.1 API Discovery (`discovery.blood`)
- Query `/api`, `/api/v1`, `/apis`, and `/apis/<group>/<version>` (`APIGroupList`, `APIResourceList`).
- Build a `Discovery` index exposing:
  - All groups, preferred versions, and resources (including CRDs).
  - `short_names` (`po`, `deploy`, `svc`, `cm`, `ns`, etc.), `verbs` (`list`, `watch`, `delete`, etc.), `scope` (`Namespaced` vs `Cluster`), and `categories` (`all`).
  - Lookup helpers: `resolve(query: str)` matching kind, plural, or shortname -> `ApiResource` ready for `Api.namespaced_with<DynamicObject>`.
- `Client.apiserver_version()` (`GET /version`).

### 2.2 Full `Kubeconfig` Model & Multi-File Merge
- Expose `Kubeconfig` struct (`contexts`, `clusters`, `users`, `current_context`) so a TUI can list and switch contexts live without re-parsing files.
- Merge all colon-separated paths in `$KUBECONFIG` following `kubectl` precedence rules (first definition wins).

### 2.3 `exec` Credential Plugins & Token Refresh
- Parse `user.exec` (`apiVersion`, `command`, `args`, `env`, `interactiveMode`) from kubeconfig.
- Execute credential plugin via `std.sys.Process`, parse `ExecCredential` JSON (`status.token`, `status.expirationTimestamp`), and cache tokens until shortly before expiry.
- Support reloading `tokenFile` / in-cluster ServiceAccount projected tokens on expiry or `401 Unauthorized`.

### 2.4 Phase 2 Tests
- Mock `/api` + `/apis` discovery responses including CRDs and short-name resolution.
- Multi-file `$KUBECONFIG` merge with `std.sys.MemFs`.
- `exec` credential JSON parsing, caching, and expiry refresh.

---

## Phase 3: Streaming Logs, Subresources & Diagnostic Resource Types (Done)

*Covers daily operational workflows and Sofka's incident diagnostics (`X` view).*

### 3.1 Pod Logs (`logs.blood`)
- `LogParams` (`container`, `follow`, `previous`, `since_seconds`, `tail_lines`, `timestamps`, `limit_bytes`).
- `Api<Pod>.logs(name, params) -> str` (buffered).
- `Api<Pod>.log_stream(name, params) -> LogStream` (`linear struct` yielding lines incrementally via `http.Client.open` + `read_body`).

### 3.2 Subresources & Bulk Operations
- Generic subresource methods on `Api<K>`: `get_subresource`, `create_subresource`, `replace_subresource`, `patch_subresource`.
- `Scale` (`autoscaling/v1`) subresource helpers (`get_scale`, `patch_scale`) for scaling Deployments/StatefulSets/ReplicaSets.
- `Api<K>.delete_collection(dp, lp)` for bulk deletes.
- `SelfSubjectAccessReview` helper for RBAC capability checks (e.g. disabling unavailable UI actions).

### 3.3 Extended Resource Types
- `kube.core.v1`: `Event`, `Node`, `PersistentVolume`, `PersistentVolumeClaim`, `ServiceAccount`, `Endpoints`.
- `kube.apps.v1`: `ReplicaSet`, `StatefulSet`, `DaemonSet`.
- `kube.batch.v1`: `Job`, `CronJob`.
- `kube.networking.v1`: `Ingress`.

### 3.4 Phase 3 Tests
- Chunked streaming `LogStream` across split lines and clean `close`.
- `Scale` subresource, `delete_collection`, and JSON round-trips for all new resource types.

---

## Phase 4: WebSocket `exec`/`port-forward`, Live Tests & OpenAPI Codegen (Done)

### 4.1 WebSocket `exec` & `port-forward`
- Implement Kubernetes 1.30+ WebSocket subprotocols (`v5.channel.k8s.io` for `exec`/`attach`, `v4.channel.k8s.io` for `portforward`) on top of Blood's `pkg/http` WebSocket client.
- Support background port-forward sessions that don't block the TUI event loop.

### 4.2 Real-Socket & Live Cluster Tests
- Add loopback HTTP server integration tests using `http.Client.Live` + `http.server` (real TCP sockets, chunked transfer encoding, timeouts).
- Add an opt-in live cluster smoke test (`KUBE_LIVE_TEST=1`) against a local `kind` cluster / `kubectl proxy`.

### 4.3 OpenAPI Codegen & TLS Parity
- Build a code generator reading Kubernetes OpenAPI v2/v3 schemas to emit complete `kube.core.v1` / `kube.apps.v1` / etc. Blood structs.
- Wire mTLS client certificates (`Config.tls.client_cert_pem` / `client_key_pem`) and `insecure_skip_tls_verify` as soon as Blood's `pkg/tls` exposes client-cert / verifier hooks.

---

## Execution Order

1. **Start with Phase 1** (`Client` read-only + timeouts + impersonation -> `Store<K>` + `Watcher<K>` + `Reflector` + fault-injection tests).
2. **Proceed to Phase 2** (`Discovery` -> multi-context `Kubeconfig` -> `exec` auth).
3. **Proceed to Phase 3** (`LogStream` -> subresources -> extended core/apps/batch/networking types).
4. **Proceed to Phase 4** (WebSocket `exec`/`port-forward`, real-socket tests, OpenAPI codegen).
