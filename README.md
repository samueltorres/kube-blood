<p align="center">
  <img src="assets/logo.svg" alt="kube-blood logo" width="160" height="160">
</p>

<h1 align="center">kube-blood</h1>

<p align="center">
  A typed, effect-safe Kubernetes client and informer runtime for <a href="https://github.com/anomalyco/blood">Blood</a>, modeled after <a href="https://kube.rs"><code>kube-rs</code></a>.
</p>

<p align="center">
  <a href="https://github.com/samueltorres/kube-blood/actions/workflows/ci.yml">
    <img src="https://github.com/samueltorres/kube-blood/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
</p>

> **Status:** `v0.1.3` targeting Blood `v0.0.19`. Because Blood is pre-alpha, APIs and underlying `http`/`tls` dependencies are not yet recommended for production security-critical workloads.

---

## Highlights

- **Typed & dynamic API client (`Api<K>`)** — `get`, `get_opt`, `list`, `create`, `replace`, `patch` (Server-Side Apply, Merge, Strategic, JSON), `delete`, `delete_collection`, status/scale/generic subresources, and `SelfSubjectAccessReview` (`Client.can_i`). Works identically with built-in structs and unstructured `DynamicObject` CRDs.
- **Linear streaming handles** — `WatchStream<K>` and `LogStream` are `linear struct`s so open HTTP/NDJSON streams cannot be silently leaked.
- **Informer runtime (`kube.runtime`)** — `Watcher<K>` handles paginated initial lists, `resourceVersion` resumption, silent `BOOKMARK` tracking, automatic `410 Gone` relists, and exponential backoff. `Cache<K>` / `Store<K>` perform atomic swaps on `InitDone` and expose a monotonic `generation()` counter for zero-flicker UIs.
- **Kubeconfig, auth & guardrails** — `Config.infer()` (kubeconfig or in-cluster ServiceAccount), multi-file `$KUBECONFIG` merge (first-wins precedence), custom CA PEM roots (`KubeTlsRoots`), `exec` credential plugins with token expiry caching, impersonation headers, timeouts, and a `read_only` mode that rejects mutating verbs before hitting the network.
- **Discovery & WebSockets** — `/api`, `/apis`, and `/version` discovery with short-name resolution (`po`, `deploy`, `svc`, ...), plus Kubernetes `v5.channel.k8s.io` (`exec`/`attach`) and `v4.channel.k8s.io` (`portforward`) WebSocket framing.
- **Deterministic testing** — all I/O runs through Blood effect services (`http.Client`, `std.sys.Fs`, `std.sys.Env`, `std.sys.Clock`, `std.sys.Process`), so CRUD, chunked watches, relists, backoff, and `$KUBECONFIG` merging are tested completely offline.

---

## Installation

Add `kube-blood` to your Blood package (Blood pins it in `package.lock` by git tag, commit, and BLAKE3 hash):

```sh
blood pkg add github:samueltorres/kube-blood@v0.1.3
```

Required Blood version: **`v0.0.19`** (see [package.lock](package.lock)).

---

## Quickstart

### List and inspect Pods

```blood
let client = Client.try_default()?
let pods = Api.default_namespaced<kube.core.v1.Pod>(client)

// List with a label selector
let list = pods.list(ListParams.default().labels("app=web"))?
for i in 0u64..list.items.len() {
    let name = list.items[i].metadata.name ?? ""
    std.sys.Stdio.write_out("$name\n")?
}

// Fetch one resource, returning .None on 404 Not Found
let maybe_pod = pods.get_opt("web-0")?
```

### Watch a stream (linear handle)

`WatchStream<K>` is linear, so it must be explicitly closed:

```blood
let stream = pods.watch(WatchParams.default().labels("app=web"))?
defer { WatchStream.close(move stream) }

while stream.next()? is .Some(event) {
    match event {
        WatchEvent.Added { object } => {}
        WatchEvent.Modified { object } => {}
        WatchEvent.Deleted { object } => {}
        WatchEvent.Bookmark { resource_version } => {}
        WatchEvent.Error { status } => {}
    }
}
```

### Informer `Watcher<K>` + `Cache<K>`

`Watcher<K>` manages paginated initial lists, `BOOKMARK` tracking, `410 Gone` relists, and backoff. `Cache<K>` stages relist pages and swaps atomically on `InitDone`:

```blood
let watcher = kube.runtime.Watcher.new(
    pods,
    kube.runtime.WatcherConfig.default().labels("app=web"),
)
defer { kube.runtime.Watcher.close(move watcher) }

let cache = kube.runtime.Cache.new<kube.core.v1.Pod>()
while watcher.next()? is .Some(ev) {
    cache.apply_event(move ev)
    // cache.generation() increments only on real state changes
}
```

### API discovery & CRDs (`DynamicObject`)

```blood
let discovery = kube.Discovery.run(client)?
if discovery.resolve("deploy") is .Some(res) {
    let api = Api.namespaced_with<kube.DynamicObject>(client, "default", res.api_resource)
    let items = api.list()?
}
```

### Pod logs, scaling & RBAC checks

```blood
// Buffered or line-by-line streaming logs
let text = pods.logs("web-0", LogParams.default().with_container("nginx").with_tail_lines(100))?
let log_stream = pods.log_stream("web-0", LogParams.default().with_follow(true))?
defer { LogStream.close(move log_stream) }

// Read-only safety guardrail & RBAC check
let ro_client = Client.new(Config.new("https://k8s.local:6443").with_bearer("token").with_read_only(true))
let allowed = ro_client.can_i(ResourceAttributes {
    verb: .Some("delete"),
    resource: .Some("pods"),
    r#namespace: .Some("default"),
})?
```

---

## Built-in Resource Types

| Group / Version | Types |
|---|---|
| `kube.core.v1` | `Namespace`, `Pod`, `ConfigMap`, `Secret`, `Service`, `Event`, `Node`, `PersistentVolume`, `PersistentVolumeClaim`, `ServiceAccount` |
| `kube.apps.v1` | `Deployment`, `ReplicaSet`, `StatefulSet`, `DaemonSet` |
| `kube.batch.v1` | `Job`, `CronJob` |
| `kube.networking.v1` | `Ingress` |

For CRDs or resources not listed above, use `kube.DynamicObject` with `Api.namespaced_with` / `Api.all_with`, or generate structs from your cluster's OpenAPI v2 schema:

```sh
kubectl get --raw /openapi/v2 > swagger.json
python3 tools/openapi_gen.py swagger.json \
  --namespace kube.core.v1 \
  --prefix io.k8s.api.core.v1. \
  --out generated_core_v1.blood
```

---

## Development

```sh
blood check    # type, ownership, and effect checks
blood test     # 37 unit and in-process mock-server tests
blood lint     # advisory lints
```

### Package Layout

| File(s) | Purpose |
|---|---|
| `api.blood`, `client.blood`, `resource.blood`, `dynamic.blood` | `Client`, `Api<K>`, `Resource` trait, `DynamicObject`, `WatchStream<K>` |
| `config.blood`, `kubeconfig.blood` | `Config`, `Kubeconfig` loading/merging, in-cluster auth, `exec` plugins, `KubeTlsRoots` |
| `meta.blood`, `params.blood`, `error.blood` | `ObjectMeta`, `Status`, `Error`, query/patch/delete/watch params |
| `runtime_watcher.blood`, `runtime_store.blood` | `kube.runtime` informer `Watcher<K>`, `Cache<K>`, `Store<K>`, `Reflector` |
| `discovery.blood`, `logs.blood`, `subresources.blood`, `ws_exec.blood` | Discovery, `LogStream`, `Scale` / `can_i`, WebSocket `exec` & `portforward` |
| `core_v1.blood`, `apps_v1.blood`, `batch_v1.blood`, `networking_v1.blood` | Built-in Kubernetes resource types |
| `*_tests.blood` | Unit, mock-server, runtime, discovery, streaming, and WS tests |
| `tools/openapi_gen.py` | OpenAPI v2 → Blood struct & `Resource` generator |

---

## Releases

Library versions are tracked in [package.blood](package.blood) (`version`) and [lib.blood](lib.blood) (`VERSION`). Pushing a `vX.Y.Z` tag triggers [.github/workflows/release.yml](.github/workflows/release.yml), which verifies the tag matches both files, runs `blood check` and `blood test`, and creates a GitHub Release with generated notes.

See [PLAN.md](PLAN.md) for architecture notes and completed milestones.
