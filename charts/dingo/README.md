# dingo

Deploys [Dingo](https://github.com/blinklabs-io/dingo) — the Go implementation
of a Cardano blockchain node from Blink Labs — as a Kubernetes StatefulSet.

## TL;DR

```console
helm install my-dingo oci://ghcr.io/blinklabs-io/helm-charts/charts/dingo
```

## Introduction

The chart deploys a single-replica StatefulSet running `dingo` against the
Cardano `preview` network by default. Chain state is stored in a
PersistentVolumeClaim mounted at `CARDANO_DATABASE_PATH` (`/data`). An optional
init container bootstraps the database from a Mithril snapshot using dingo's
built-in Mithril client.

### Security defaults

- The container runs as the non-root `dingo` user baked into the upstream image
  (UID 1000 / GID 1000), pinned numerically via `podSecurityContext.runAsUser`
  / `runAsGroup` so kubelet can enforce `runAsNonRoot: true` without resolving
  the image's `/etc/passwd`. `fsGroup: 1000` makes the mounted PVC writable by
  the non-root user on first mount.
- The container security context drops all Linux capabilities, disallows
  privilege escalation, enables `readOnlyRootFilesystem: true`, and sets the
  `RuntimeDefault` seccomp profile. Writable scratch paths — `/tmp` and the
  `/ipc` socket directory — are provided as `emptyDir` mounts so the read-only
  root filesystem does not break the node.
- Block-producer keys are copied by a non-root init container into a
  memory-backed volume with mode `0600`, then mounted read-only by Dingo.
  The projected Secret is visible only to that init container: `fsGroup` can
  widen Secret file permissions, and Dingo rejects group-readable signing keys.
  Keys are staged once per Pod. After updating an external Secret, replace the
  Pod: restarting only the process or container keeps the previous staged keys.
  Set `blockProducer.podAnnotations` to a credential revision that changes with
  each rotation to trigger replacement; inline keys already have a checksum.
- The ServiceAccount API token is not automounted
  (`automountServiceAccountToken: false`); dingo does not talk to the
  Kubernetes API.

### Leios vote signing key

A block producer can optionally load a Leios BLS12-381 vote signing key. It is
off by default; without it the node still forges blocks but does not vote on
Leios endorser blocks.

- Inline keys: add an entry named `bls.skey` to `blockProducer.keys`, in the
  same JSON key-file format as the other keys.
- Existing Secret: set `blockProducer.blsKey` to the data key that holds the
  file. It is projected only when set.

When configured, the init container stages the key as `/keys/bls.skey` with
mode `0600` and the chart sets `DINGO_LEIOS_VOTE_SIGNING_KEY_FILE=/keys/bls.skey`.
Dingo rejects a key file readable by group or other users.

### Listener ports

The chart passes `service.ports.relay`, `service.ports.private` and
`service.ports.metrics` to Dingo as `CARDANO_PORT`, `CARDANO_PRIVATE_PORT` and
`CARDANO_METRICS_PORT`, so the listener matches the Service and `containerPort`.
A value set under `environment` takes precedence and is not duplicated.

`environment.CARDANO_BIND_ADDR` defaults to `0.0.0.0`. Dingo uses this shared
address for the relay and public API listeners (Blockfrost, Mesh, UTxO RPC).
An explicit override is passed through; setting it to `127.0.0.1` also prevents
Services from reaching the relay. Dingo does not support `DINGO_API_BIND_ADDR`.

Non-zero API ports exposed by this chart (under `environment` or
`service.ports`) require
`service.private.enabled: true`; otherwise rendering fails. The private opt-in
always renders a NetworkPolicy, including when `networkPolicy.enabled` is false.
Configure `networkPolicy.privateIngressFrom` for authorized clients and use a CNI
that enforces NetworkPolicy. Empty private peers deny API ingress, including
traffic through the compatibility Service or directly to the Pod IP.

### Readiness and draining

Set `availability.enabled: true` to keep a starting, backfilling or lagging node
out of Service endpoints. The probe calls Dingo's native `/readyz` endpoint,
which checks the wall-clock slot gap, database availability, snapshot restore
and producer readiness. It also connects to the relay listener and, when the
private Service is enabled, the node-to-client TCP listener. In API storage
mode it checks all configured API TCP listeners and requires a successful
Blockfrost `/api/v0/blocks/latest` query when Blockfrost is enabled.
Midnight is checked only when
`DINGO_MIDNIGHT_SERVER_ENABLED` is true, matching its separate server switch.

```yaml
minReadySeconds: 30
availability:
  enabled: true
  maxSlotLag: 1000
```

This requires a Dingo image with native `/readyz`, GNU `wget`, `bash` and
`timeout`. Probes run inside the container against `127.0.0.1`; listeners must
accept loopback connections. The health port is not added to any Service or
NetworkPolicy rule. Readiness failure removes Service endpoints without
restarting Dingo, so a multi-hour bootstrap or index rebuild can finish.
Headless DNS can still publish unready addresses for peer discovery; clients
using those addresses directly must check readiness themselves.

`DINGO_HEALTH_PORT` and `DINGO_HEALTH_READY_GAP_SLOTS` in `environment` override
`availability.healthPort` and `availability.maxSlotLag`. A zero health port or
slot tolerance is rejected when availability is enabled. The gap is measured
against wall-clock slots, and the default preserves Dingo's native 1,000-slot
staleness tolerance so quiet networks do not cause unnecessary evictions.
API port overrides
follow the same environment precedence as the Services; string `"0"` disables
a listener check. Auto selects HTTPS when `DINGO_API_TLS_MODE` is `server`
and HTTP otherwise.
Set `availability.blockfrostScheme` to `http` or `https` when YAML or a provider
override configures Blockfrost TLS independently. The loopback HTTPS query
skips certificate
validation because the certificate identifies the public API hostname.

The probe has a total deadline for each query and connection. By default it
runs every 30 seconds, requires two successes to become Ready, and two failures
to become unready. `minReadySeconds` controls the StatefulSet's stabilization
window before rolling its next replica; it defaults to zero.

On termination, the pod first leaves Service endpoints, then the native
pre-stop sleep gives proxies `availability.drainDelaySeconds` (default 30)
to stop selecting it. The remaining termination grace lets Dingo shut down.
The grace period must exceed the drain delay. Native sleep requires Kubernetes
1.30 or newer; set the delay to zero on older clusters. Existing streaming
connections can still close and must reconnect. Readiness cannot preserve
availability when a single serving replica is replaced; retain a ready peer
before upgrading another replica or AZ.

### OpenTelemetry export

Tracing, OTLP logs and OTLP metrics are disabled by default. Enable the signals
you need under `observability`; first-class values replace matching entries in
`environment` so each environment variable is rendered once.

```yaml
observability:
  tracing:
    enabled: true
    sampleRatio: "0.1"
    alwaysSamplePools:
      - pool1example
  otlp:
    endpoint: https://collector.example:4318
    protocol: http/protobuf
    logs: true
    metrics: true
    headersSecret:
      name: otel-headers
      key: headers
  resourceAttributes:
    deployment.environment: production
```

When tracing or an OTLP log or metric exporter is enabled, the chart adds the
pod name, namespace, node name and Cardano network to
`OTEL_RESOURCE_ATTRIBUTES`. Additional attributes are appended from
`observability.resourceAttributes`. The Kubernetes identity and Cardano network
keys are chart-managed and cannot be overridden. Attribute values are
percent-encoded as required by the OpenTelemetry environment format.

`observability.tracing.serviceName` defaults to the release fullname while
tracing is active. Empty pool IDs are discarded and the remaining IDs are
trimmed and joined with commas. The OTLP headers Secret reference is required,
not optional: a missing Secret or key prevents the pod from starting instead
of silently exporting without its configured headers.

### Keeping the StatefulSet on uninstall

`statefulsetAnnotations` sets annotations on the StatefulSet object only.
`helm.sh/resource-policy: keep` there makes `helm uninstall` leave the
StatefulSet, its pod and its PersistentVolumeClaim in place, so another manager
can take over a running node.

The pod template carries the chart version in its `helm.sh/chart` label, so
any upgrade to a new chart version replaces the pod under the default `RollingUpdate` strategy. To add the
annotation without restarting the node, set both values in the same upgrade:

```yaml
statefulsetAnnotations:
  helm.sh/resource-policy: keep
updateStrategy:
  type: OnDelete
```

With `OnDelete` the running pod keeps its template until it is deleted or the
next manager rolls it.

Uninstalling still deletes the release's other resources, including its
Services, its NetworkPolicy, its ServiceAccount and the ConfigMaps the pod
template mounts. The running pod keeps working, but a pod recreated from the
kept template, for example after its node fails, cannot start until the next
manager replaces that template.

Until the next manager applies its own policy, no chart policy restricts
ingress to the pod, which matters for a block producer or an enabled private
listener. Uninstalling the release and creating its replacement in the same
rollout shortens that window to about one reconcile but does not close it. To
keep ingress restricted throughout, apply a NetworkPolicy managed outside this
release that selects the pod and allows only the intended peers before
uninstalling, and remove it once the next manager's policy is in place:
NetworkPolicies are additive, so a bridging policy left behind can widen
the replacement's allowed ingress.

### Service exposure

Service exposure is split into tiers so public relay traffic is separated from
the private node API and metrics:

- `<release>-dingo-relay` — the public P2P relay Service. This is the **only**
  Service intended for external exposure and it carries **only** the relay
  port. It defaults to `ClusterIP`.
- `<release>-dingo-private` — the node private API plus optional local APIs
  (UTxO RPC, Blockfrost, Mesh). `ClusterIP` only; never published externally.
  Disabled by default, matching the operator's node-to-client opt-in.
- `<release>-dingo-metrics` — the Prometheus metrics endpoint. `ClusterIP`
  only.

For a safe upgrade, the chart also renders a backward-compatibility Service that
preserves the original `<release>-dingo` name:

- `<release>-dingo` — compatibility Service carrying relay, private, metrics,
  and enabled API ports when its type is `ClusterIP`. For `LoadBalancer` and
  `NodePort`, it carries **only relay** so private endpoints stay internal. It
  exists so existing consumers, DNS references, and monitoring bindings that
  still target `<release>-dingo` keep working during migration. Enabled by
  default.

  To avoid dropping external reachability on upgrade, it inherits the legacy
  `service.type` (and `service.sessionAffinity` / `service.annotations`). A
  release that previously set `service.type: LoadBalancer` keeps the same
  Service name — and therefore the same cloud load balancer and external
  address — after upgrade. Before upgrading an externally exposed legacy
  Service, enable private access with its authorized peers and move private API
  and metrics clients to the internal `-private`
  and `-metrics` Services or an authenticated gateway. External access to
  those ports is intentionally removed. Fresh installs default to `ClusterIP`.

  To complete the hardened split, move consumers to the tiered
  relay/private/metrics Services (publish the relay via `service.relay.type`),
  then disable the compatibility Service:

  ```yaml
  service:
    compatibility:
      enabled: false
  ```

To publish the relay on the public Cardano network, explicitly opt in:

```yaml
service:
  relay:
    type: LoadBalancer
    loadBalancerSourceRanges:
      - 0.0.0.0/0
```

A LoadBalancer or NodePort Service with `externalTrafficPolicy: Cluster`
source-NATs inbound peers. Peers that enter through the same node then reach
dingo from that node's address, and dingo keys inbound accounting by host, so it
treats them as one. `externalTrafficPolicy: Local` preserves client source IPs
where the Service allows it. Otherwise, when the node has a public address, bind
the relay directly to it. This needs a CNI with the `portmap` plugin, and nothing
else on the node may use that port:

```yaml
service:
  relay:
    hostPort: 6000
```

The private API and metrics ports stay internal. To reach them from outside the
cluster, front them with an authenticated ingress/gateway. Before enabling
`service.private.enabled`, configure authorized peers and ensure the CNI
enforces NetworkPolicy. The opt-in sets `CARDANO_PRIVATE_BIND_ADDR` to
`0.0.0.0` unless explicitly overridden, and always renders a NetworkPolicy,
even if `networkPolicy.enabled` is false. Empty peer lists deny private access:

```yaml
service:
  private:
    enabled: true
networkPolicy:
  enabled: true
  privateIngressFrom:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: my-app-namespace
  metricsIngressFrom:
    - namespaceSelector:
        matchLabels:
          kubernetes.io/metadata.name: monitoring
```

For relay nodes, enabling NetworkPolicy leaves P2P open to all sources unless
`networkPolicy.relayIngressFrom` restricts it. Private API and metrics ports
are allowed only from their configured peers; empty peer lists deny ingress.

Block producers always get a NetworkPolicy, even when `networkPolicy.enabled`
is false. All ingress is denied until explicitly granted. Before upgrading a
block producer, grant its relays access with `relayIngressFrom` and its
monitoring clients access with `metricsIngressFrom`. For example:

```yaml
networkPolicy:
  relayIngressFrom:
    - podSelector:
        matchLabels:
          app.kubernetes.io/instance: my-relay
  metricsIngressFrom:
    - namespaceSelector:
        matchLabels:
          dingo.blinklabs.io/metrics: allowed
      podSelector:
        matchLabels:
          dingo.blinklabs.io/metrics: allowed
```

The metrics example matches the operator's explicit grant: label both the
monitoring pod and its namespace. Metrics access does not grant private API
access. Egress remains open for DNS, Cardano peers, and Mithril.

## Image pinning, provenance, and SBOM

The chart references the image by mutable tag by default. For reproducible,
tamper-evident deployments, pin the image by immutable digest:

```yaml
image:
  repository: ghcr.io/blinklabs-io/dingo
  digest: "sha256:<digest>"
```

When `image.digest` is set, the container is referenced as
`repository@sha256:...` and the mutable `tag` is ignored, so a deployment always
resolves to the exact image content.

Resolve the digest for a given tag:

```console
docker buildx imagetools inspect ghcr.io/blinklabs-io/dingo:0.103.0 \
  --format '{{.Manifest.Digest}}'
```

### Verify provenance and SBOM before pinning

The [image release workflow](https://github.com/blinklabs-io/dingo/blob/main/.github/workflows/publish.yml)
creates GitHub build provenance attestations for architecture-specific images.
Resolve the digest for the architecture you will run (for example, the
`0.103.0-amd64` or `0.103.0-arm64` tag) and verify it before pinning:

```console
gh attestation verify oci://ghcr.io/blinklabs-io/dingo@sha256:<digest> \
  --repo blinklabs-io/dingo \
  --signer-workflow blinklabs-io/dingo/.github/workflows/publish.yml
```

Do not assume the combined multi-architecture index has its own attestation;
verify each selected architecture's image. The release workflow does not
currently publish a signed SBOM. If your deployment requires an SBOM, obtain
one tied to the same digest and verify its issuer before pinning. When an SPDX
SBOM attestation is available, use
[GitHub CLI attestation verification](https://cli.github.com/manual/gh_attestation_verify)
to verify and inspect it:

```console
gh attestation verify oci://ghcr.io/blinklabs-io/dingo@sha256:<digest> \
  --repo blinklabs-io/dingo \
  --signer-workflow blinklabs-io/dingo/.github/workflows/publish.yml \
  --predicate-type https://spdx.dev/Document/v2.3 \
  --format json --jq '.[].verificationResult.statement.predicate'
```

Only pin a digest after the required verification succeeds. Missing provenance
or SBOM attestations do not count as successful verification.

## Prerequisites

- Kubernetes 1.21+ (NetworkPolicy support if `networkPolicy.enabled=true`)
- Helm 3.8+ (for OCI registry support)
- A default StorageClass (or set `persistence.storageClass`)

## Values reference

See [`values.yaml`](values.yaml) for the full list of tunables. Key knobs:

| Key                             | Description                                               | Default                        |
| ------------------------------- | --------------------------------------------------------- | ------------------------------ |
| `image.repository`              | Image name                                                | `ghcr.io/blinklabs-io/dingo`   |
| `image.tag`                     | Image tag (used when `image.digest` is empty)             | `0.103.0`                       |
| `image.digest`                  | Immutable image digest (`sha256:...`); overrides tag      | `""`                           |
| `automountServiceAccountToken`  | Mount the SA token into the pod                           | `false`                        |
| `podSecurityContext`            | Pod-level security context                                | non-root, seccomp RuntimeDefault |
| `securityContext`               | Container security context                                | drop ALL, read-only rootfs     |
| `service.relay.type`            | Public relay Service type                                 | `ClusterIP`                    |
| `service.relay.hostPort`        | Bind the relay port on the node; keeps peer source IPs     | `""` (disabled)                |
| `service.private.enabled`       | Opt into the private API listener, Service and ingress policy | `false`                    |
| `service.metrics.enabled`       | Render the metrics (ClusterIP) Service                    | `true`                         |
| `service.compatibility.enabled` | Render the `<release>-dingo` compatibility Service        | `true`                         |
| `networkPolicy.enabled`         | Enable relay policy; always rendered for producers and private-Service opt-ins | `false`       |
| `networkPolicy.relayIngressFrom` | P2P peers; empty allows relay ingress and denies block-producer ingress | `[]`             |
| `observability.tracing.enabled` | Enable OpenTelemetry tracing                              | `false`                        |
| `observability.tracing.serviceName` | Trace service name; release fullname while enabled   | `""`                           |
| `observability.tracing.sampleRatio` | Fraction of new traces sampled                       | `""` (Dingo default)           |
| `observability.tracing.alwaysSamplePools` | Pool IDs whose block traces are always sampled | `[]`                            |
| `observability.otlp.endpoint`   | Shared OTLP collector endpoint                           | `""`                           |
| `observability.otlp.protocol`   | OTLP transport (`grpc` or `http/protobuf`)                | `""` (SDK default)             |
| `observability.otlp.logs`       | Export logs over OTLP                                     | `false`                        |
| `observability.otlp.metrics`    | Export metrics over OTLP                                  | `false`                        |
| `observability.otlp.headersSecret` | Secret reference for `OTEL_EXPORTER_OTLP_HEADERS`     | empty                          |
| `observability.resourceAttributes` | Additional OpenTelemetry resource attributes           | `{}`                           |
| `mithril.enabled`               | Bootstrap the DB from a Mithril snapshot                  | `true`                         |
| `persistence.size`              | PVC size                                                  | `60Gi`                         |

### Additional private APIs

Kupo, Bark, and Midnight ports default to zero. Set `service.ports.kupo`,
`service.ports.bark`, and `service.ports.midnight` alongside the corresponding
Dingo listener configuration. Non-zero `DINGO_PLUGINS_API_KUPO_CONFIG_PORT`,
`DINGO_BARK_PORT`, and `DINGO_MIDNIGHT_PORT` environment values override those
ports. Configuring any of these ports requires `service.private.enabled`;
rendering fails without this access gate. The private Service and its
NetworkPolicy include these endpoints; externally exposed relay and
compatibility Services exclude them.

Enable `service.private.enabled` and configure `networkPolicy.privateIngressFrom`
for authorized clients. Midnight indexing and serving require their separate
Dingo enable flags; a Service port alone does not start a listener.

### Native API TLS

Set `apiTLS.existingSecret` to an existing TLS Secret in the release namespace.
The chart projects only `tls.crt` and `tls.key` into the serving container at
`/tls`, read-only with mode `0440`. The default pod fsGroup grants the non-root
Dingo process access; the bootstrap container does not receive the Secret.

Configure the native API TLS policy through environment values:

```yaml
apiTLS:
  existingSecret: dingo-api-tls
environment:
  DINGO_API_TLS_MODE: server
  DINGO_API_TLS_CERT_FILE_PATH: /tls/tls.crt
  DINGO_API_TLS_KEY_FILE_PATH: /tls/tls.key
```

The shared policy covers Blockfrost, Kupo, Mesh, and UTxORPC. Bark uses the
legacy `TLS_CERT_FILE_PATH` and `TLS_KEY_FILE_PATH` environment settings:
Dingo passes those root paths to [Bark's server configuration](https://github.com/blinklabs-io/dingo/blob/799c9105733d7695f9bc277b193eb78d803cceec/node.go#L1521-L1526),
and [Bark loads the keypair when TLS is enabled](https://github.com/blinklabs-io/dingo/blob/799c9105733d7695f9bc277b193eb78d803cceec/bark/bark.go#L605-L620).
Certificate issuance and renewal belong to the Secret owner, such as
cert-manager. Dingo loads certificates at startup: replace the pod after a
renewal so the listeners present the renewed certificate. The mounted Secret
uses directory projection rather than subPath so updates reach the filesystem.
