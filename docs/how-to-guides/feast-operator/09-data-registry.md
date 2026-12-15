# Guide 9 — Data Registry

The operator can provision a **Data Registry** server — a shared, cross-namespace Feast REST
API for data asset discovery. It is deployed as a dedicated two-container pod (feast-server +
kube-rbac-proxy sidecar) with its own HTTPS Service, Route, RBAC, and observability stack.

---

## Enabling the Data Registry

The Data Registry is activated by annotating a `FeatureStore` CR:

```yaml
apiVersion: feast.dev/v1
kind: FeatureStore
metadata:
  name: data-registry
  annotations:
    dataregistry.opendatahub.io/enabled: "true"
spec:
  # Required by the CRD. Ignored in data-registry mode; the operator uses data_registry.
  feastProject: data_registry
```

{% hint style="info" %}
The example above uses the minimal configuration. `metadata.name` must be `data-registry`.
`spec.feastProject` is ignored in this mode. All other standalone FeatureStore
customizations (registry backend, persistence, resources, TLS, etc.) are also
available for data-registry CRs. For instance, to use a SQL-backed registry:

```yaml
apiVersion: feast.dev/v1
kind: FeatureStore
metadata:
  name: data-registry
  annotations:
    dataregistry.opendatahub.io/enabled: "true"
spec:
  feastProject: data_registry
  services:
    registry:
      local:
        persistence:
          store:
            type: sql
            secretRef:
              name: registry-db-secret
```

See [Guide 1 — Basic](01-basic.md) and [Guide 5 — Security](05-security.md)
for the full set of configuration options.
{% endhint %}

The annotated FeatureStore must be named `data-registry`. Any other `metadata.name` is
rejected with `Ready=False` and `DataRegistry=False` (`DataRegistryNameRejected`). The
operator does not deploy a data-registry workload for that CR, and it removes one if it
was created under an older release.

`spec.feastProject` is still required by the CRD, but **data-registry mode ignores it**.
The catalog server already uses the fixed project `data_registry`. Applying the value
from the spec would register that name as a feature store and the UI would show it
with empty counts. The operator always sets `status.applied.feastProject`, `FEAST_PROJECT`,
and `feature_store.yaml` `project` to `data_registry`. `spec.feastProject` is left as written.

When the data-registry deployment is ready, the FeatureStore and DataRegistry conditions
report: `You are running in data registry mode, feastProject value will be ignored`.

Two prerequisites must be met before the annotation takes effect:

1. **Namespace label** — the namespace must carry `opendatahub.io/data-registry=true`.
   This label is applied by the platform operator (ODH/RHOAI module reconciliation), not by
   end users.
2. **Singleton** — only one annotated FeatureStore CR is allowed cluster-wide. If a second
   CR carries the annotation, it is rejected with `DataRegistryReady=False`. The oldest CR
   (by `metadata.creationTimestamp`) wins. The CR must still be named `data-registry`.

### Annotation strictness

Only the exact string `"true"` activates data-registry mode. Values like `"True"`, `"yes"`,
or `"1"` are logged as warnings and ignored — the CR reconciles in standard Feast mode.

---

## What gets deployed

When enabled, the operator creates the following resources:

| Resource | Name pattern | Scope |
|----------|-------------|-------|
| Deployment | `feast-{cr-name}-data-registry` | Namespaced |
| Service | `feast-{cr-name}-data-registry` (ports: 443→8443, 8000→8000) | Namespaced |
| ConfigMap (auth) | `feast-{cr-name}-data-registry-auth` | Namespaced |
| ConfigMap (CA bundle) | `feast-{cr-name}-data-registry-cabundle` | Namespaced |
| Route | `feast-{cr-name}-data-registry` (ReEncrypt) | Namespaced |
| ServiceMonitor | `feast-{cr-name}-data-registry` | Namespaced |
| ClusterRole (viewer) | `feast-data-registry-viewer` | Cluster |
| ClusterRole (admin) | `feast-data-registry-admin` | Cluster |
| ClusterRoleBinding | `feast-{cr-name}-data-registry-auth-delegator` | Cluster |

All namespaced resources are owned by the FeatureStore CR and garbage-collected on deletion.
Cluster-scoped resources (ClusterRoles, ClusterRoleBinding) are managed via a finalizer —
they are cleaned up when the CR is deleted or the annotation is removed.

---

## Two-container pod architecture

```
kube-rbac-proxy :8443 (HTTPS)  ──HTTP 127.0.0.1:6572──►  feast-server
     │                                                         │
     │ TokenReview + SAR                           SAR (/projects)
     │ on "registries" resource                   per-namespace filtering
     │                                                         │
     └─── :8000 /metrics (Prometheus, direct scrape) ──────────┘
```

- **kube-rbac-proxy** terminates TLS and enforces per-tenant authorization via
  SubjectAccessReview on `dataregistry.opendatahub.io/registries`. The SAR **namespace**
  is the Feast project (Kubernetes namespace) from `/v1/{project}/...` path capture or from
  `?project=` on legacy registry REST — not the data-registry install namespace.
- **feast-server** runs `feast serve_registry --rest-api` with `DATA_REGISTRY_ENABLED=true`.
  It performs server-side SubjectAccessReview (SAR) for `/projects`, `/v1/projects`, and
  `/search` (listed in `--ignore-paths` because they span multiple tenants). Catalog
  `GET /v1/{project}/search` is tenant-scoped and goes through the proxy SAR, not
  ignore-paths. Iceberg `HEAD` is authorized as Kubernetes `get`.

### Resource limits

| Container | CPU request | CPU limit | Memory request | Memory limit |
|-----------|-------------|-----------|----------------|-------------|
| feast-server | 100m | 500m | 256Mi | 512Mi |
| kube-rbac-proxy | 50m | 100m | 128Mi | 256Mi |

---

## RBAC — aggregated ClusterRoles

The operator creates two ClusterRoles with standard Kubernetes RBAC aggregation labels:

| ClusterRole | Aggregates into | Verbs |
|-------------|----------------|-------|
| `feast-data-registry-viewer` | view, edit, admin, cluster-reader | get, list, watch |
| `feast-data-registry-admin` | admin | get, list, watch, create, update, patch, delete |

These operate on pseudo-resources in the `dataregistry.opendatahub.io` API group (registries,
namespaces, tables, volumes, generic-tables). Users with the standard OpenShift `view` role
automatically gain data-registry viewer access via aggregation.
The standard OpenShift `edit` role also receives these read permissions, but
its aggregated rules no longer grant Data Registry writes directly. This does
not make a project editor an effective read-only user: `edit` can run Pods as
ServiceAccounts in the project. If one of those ServiceAccounts has Data Registry
admin access, a project editor can use its token to write. Use `view` or a
custom limited role when a read-only boundary is required, and keep Data Registry
admin ServiceAccounts out of projects editable by those users.

The `connections:use` pseudo-resource is no longer granted by the Data Registry
admin role. Access to Kubernetes Secrets or Data Connect Hub data remains governed
by their separate permissions.

---

## TLS architecture

```
Client ──TLS (router cert)──► OCP Router ──TLS (service-ca)──► kube-rbac-proxy ──HTTP──► feast-server
```

TLS between the Router and the proxy is auto-provisioned via OpenShift's `serving-cert-secret-name`
annotation. No manual certificate management is required.

---

## Observability

The Data Registry exposes request metrics at `/metrics` on port `8000`:

- The feast-server starts a Prometheus metrics endpoint on **`:8000/metrics`** when
  `DATA_REGISTRY_ENABLED=true` (automatic in Data Registry mode).
- The operator exposes port `8000` on the Service (named `metrics`) so Prometheus can scrape
  directly — **no bearer token required** (metrics bypass kube-rbac-proxy).
- When the `ServiceMonitor` CRD is available, the operator creates a **ServiceMonitor** in the
  FeatureStore namespace. It selects the Data Registry Service and scrapes `/metrics` on the
  named `metrics` port. The ServiceMonitor carries
  `monitoring.opendatahub.io/scrape: "true"` so an installed RHOAI monitoring stack can select it.

Request metrics use only bounded label dimensions:

| Metric | Type | Labels | Description |
|---|---|---|---|
| `data_registry_http_requests_total` | Counter | `method`, `route`, `status_class` | Completed HTTP requests. |
| `data_registry_http_request_duration_seconds` | Histogram | `method`, `route`, `status_class` | Request duration in seconds; buckets span 5 ms to 10 s. |
| `data_registry_http_requests_in_flight` | Gauge | `method` | Requests currently being handled. |

The method label preserves `CONNECT`, `DELETE`, `GET`, `HEAD`, `OPTIONS`, `PATCH`, `POST`, `PUT`,
and `TRACE`; other methods are recorded as `OTHER`. The `route` label uses the matched FastAPI
route template or `unmatched`. The `status_class` label records the HTTP response class (`1xx`
through `5xx`). Project, user, asset, request identifiers, raw paths, and query strings are not
labels. Requests rejected by kube-rbac-proxy are not counted.

`/metrics` exports only the `data_registry_http_*` metrics. The Feast feature-server
metrics (`feast_feature_server_*`, CPU and memory) are not exported in Data Registry mode.

The `/metrics` endpoint is unauthenticated plain HTTP and bypasses kube-rbac-proxy. The operator's
Data Registry NetworkPolicy allows port `8000` from two sources: the `redhat-ods-monitoring`
namespace (the RHOAI monitoring namespace, per ODH-ADR-Operator-0010) and namespaces labelled
`network.openshift.io/policy-group=monitoring` (OpenShift monitoring). Any pod in a matching
namespace can connect to this port.

When RHOAI Monitoring is enabled, its Target Allocator selects ServiceMonitor objects carrying
the `monitoring.opendatahub.io/scrape: "true"` label and the OTel Collector scrapes them. The
series are stored in the Data Science Prometheus, alongside other RHOAI platform metrics. See the
RHOAI monitoring documentation for how to query them, and
[Example queries](#example-queries) for queries on the Data Registry metrics.

### Verify the endpoint and scrape

Check that the Data Registry ServiceMonitor has the expected label, endpoint, and Service selector:

```sh
oc get servicemonitor feast-data-registry-data-registry -n <data-registry-namespace> -o yaml
```

Make an authenticated read request to the Data Registry API using a client with access. Start the
port-forward in one terminal:

```sh
oc port-forward -n <data-registry-namespace> svc/feast-data-registry-data-registry 18000:8000
```

In another terminal, read the metrics endpoint:

```sh
curl -fsS http://localhost:18000/metrics | grep '^data_registry_http_'
```

Port-forwarding verifies the endpoint only. To verify discovery and in-cluster scraping, check
that the ServiceMonitor carries the `monitoring.opendatahub.io/scrape: "true"` label and that the
`up` series for the Data Registry job is `1` in the RHOAI monitoring stack.

### Example queries

For rate queries, wait for at least two successful scrapes before querying.

Request rate by route and status class:

```promql
sum by (route, status_class) (rate(data_registry_http_requests_total[5m]))
```

Request latency (95th percentile by route) and current in-flight requests:

```promql
histogram_quantile(
  0.95,
  sum by (le, route) (rate(data_registry_http_request_duration_seconds_bucket[5m]))
)
```

```promql
sum(data_registry_http_requests_in_flight)
```

The latency query returns `NaN` for routes with no requests in the window. The smallest histogram
bucket is 5 ms, so latencies below that are reported within the first bucket.

---

## Mode transition — important warnings

{% hint style="warning" %}
**Enabling data-registry mode on the `data-registry` FeatureStore CR cleans up standard-mode
resources** (Deployment, Services, HPAs) to avoid orphaned objects. This is by design — the
data-registry CR runs a different workload. A FeatureStore with any other name is rejected
and its existing workload is left in place.

Before annotating an existing CR:
- **Back up any data** in online/offline stores if needed — the PVCs are preserved (the PVC
  safety guard blocks the transition if the CR owns existing PVCs).
- Ensure downstream consumers (notebooks, pipelines) are updated to point to a different
  FeatureStore CR for their feature retrieval needs.
- The recommended approach is to use a **dedicated FeatureStore CR in a labeled namespace**
  rather than converting an existing feature store CR.
{% endhint %}

---

## Disabling the Data Registry

Remove the annotation (or set it to any value other than `"true"`):

```sh
kubectl annotate featurestore data-registry dataregistry.opendatahub.io/enabled- -n <namespace>
```

The operator cleans up all data-registry resources (Deployment, Service, ConfigMaps, Route,
ClusterRoles, ClusterRoleBinding, ServiceMonitor) and removes the finalizer.

---

## See also

- [Guide 3 — Serving & Observability](03-serving-and-observability.md) — standard Feast
  metrics and observability
- [Guide 5 — Security](05-security.md) — Kubernetes RBAC and TLS configuration
