# Bursa Helm chart

The chart runs one Bursa mode per release: wallet API, remote signer, or KES
agent. The API listener is explicitly bound to `127.0.0.1` by default, so the
Service omits its API port. Metrics retain their existing Service port.

## Protected API Service

Set `environment.API_LISTEN_ADDRESS` to a pod-reachable address to expose the
API through the Service. A non-loopback listener requires TLS,
`API_JWT_AUDIENCE`, and exactly one JWT trust source.

For HS256 authentication, reference a Kubernetes Secret:

```yaml
environment:
  API_LISTEN_ADDRESS: "0.0.0.0"
  API_JWT_AUDIENCE: "bursa-api"
api:
  auth:
    existingSecret: bursa-api-auth
    existingSecretKey: jwt-secret
  tls:
    secretName: bursa-api-tls
```

The TLS Secret must use type `kubernetes.io/tls` or otherwise contain
`tls.crt` and `tls.key`. The chart injects the authentication key as
`API_JWT_SECRET` and mounts the TLS pair read-only. New deployments should not
put a literal `API_JWT_SECRET` in `environment`, because Deployment manifests
are readable.

For JWKS authentication, set `environment.API_JWKS_URL` instead of
`api.auth.existingSecret`. `API_JWT_ISSUER` can additionally constrain the
issuer. Bursa requires HTTPS for a non-loopback JWKS endpoint.

| Value | Default | Purpose |
| --- | --- | --- |
| `environment.API_LISTEN_ADDRESS` | `127.0.0.1` | API bind address; a non-loopback value enables the API Service port |
| `environment.API_LISTEN_PORT` | `8080` | Container API port and Service target port |
| `api.auth.existingSecret` | empty | Secret containing the HS256 key |
| `api.auth.existingSecretKey` | `API_JWT_SECRET` | Key selected from the authentication Secret |
| `api.tls.secretName` | empty | Secret containing `tls.crt` and `tls.key` |

## Signer mode

`mode: signer` runs `bursa signer`, the remote signing service. The full
configuration reference is the
[Bursa signer runbook](https://github.com/blinklabs-io/bursa/blob/main/docs/signer/runbook.md).
`signer.config` is the signer config file: the chart sets `signer.listen_address`,
`signer.listen_port` and the TLS file paths, and passes everything else through.
Because the file is a ConfigMap, rendering fails when it carries a credential
(`mnemonic`, `api.jwt_secret`, `storage.dsn`, `signer.jwt_secret`,
`signer.watermark.dsn`). Supply those through `signer.extraEnv` with
`valueFrom`; a watermark DSN is named by `signer.watermark.dsn_env`.

- Server TLS is required: set `signer.tls.secretName` to a `kubernetes.io/tls`
  Secret. `signer.tls.clientCASecretName` (a Secret with `ca.crt`) enables mTLS
  client authentication. The chart refuses `require_client_cert: true`, because
  the kubelet HTTPS probes present no client certificate; requests to the
  signer API without one still get 401.
- Backends are listed under `signer.backends`. A `sops` backend reads
  SOPS-encrypted `*.json` key files from the Secret named by
  `signer.sopsKeys.secretName`, mounted at `/etc/bursa/signer/sops-keys`, and
  decrypts them with the age identity in `signer.ageKey.secretName`. A `sops`
  backend may set `profile` to bind it to one network; the other backend types
  and profile routing are described in the runbook.
- Each key needs a `signer.keys` entry with `allowed_requests`; a key with no
  entry can sign nothing.
- `signer.callers` maps a caller to the key hashes it may use. The subject is
  the client certificate URI SAN, else DNS SAN, else common name.
- Operational certificates need a per-KES-key grant, required since Bursa
  v0.26.0: list the cold key in the caller's `keys`, and each staged KES
  verification key under `opcerts[].kes_vkeys` for that cold key.
- `/readyz` checks that the watermark store is writable.

The watermark records the highest counter signed per key, so it must survive a
restart. A single replica can use the `file` store. Several replicas must share
one `postgres` store: the chart refuses `replicaCount` above 1 unless the
watermark type is `postgres` and its mode is `enforce`.

### Single replica

The `file` watermark is a SQLite file, so mount a PersistentVolumeClaim, which
the chart does not create, and keep two pods from opening it at once with the
`Recreate` update strategy.

```yaml
mode: signer
replicaCount: 1
updateStrategy:
  type: Recreate
signer:
  config:
    signer:
      watermark:
        type: file
        path: /var/lib/bursa/signer/watermark.sqlite
        mode: enforce
      backends:
        - name: cold
          type: sops
          path: /etc/bursa/signer/sops-keys
      callers:
        - subject: dingo-operator
          keys: ["<cold key hash>"]
          opcerts:
            - key: "<cold key hash>"
              kes_vkeys: ["<staged KES verification key>"]
      keys:
        - hash: "<cold key hash>"
          backend: cold
          allowed_requests: ["opcert"]
  tls:
    secretName: bursa-signer-tls
    clientCASecretName: bursa-signer-client-ca
  sopsKeys:
    secretName: bursa-signer-cold-keys
  ageKey:
    secretName: bursa-signer-age
  extraVolumes:
    - name: watermark
      persistentVolumeClaim:
        claimName: bursa-signer-watermark
  extraVolumeMounts:
    - name: watermark
      mountPath: /var/lib/bursa/signer
```

### Multiple replicas

Every replica points at the same PostgreSQL database. The DSN comes from a
Secret through `dsn_env`; a remote database needs `sslmode=verify-full` in it.
The database role must be able to create the watermark tables on first start.

```yaml
mode: signer
replicaCount: 2
affinity:
  podAntiAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
      - labelSelector:
          matchLabels:
            app.kubernetes.io/name: bursa
            app.kubernetes.io/instance: <release>
        topologyKey: kubernetes.io/hostname
podDisruptionBudget:
  enabled: true
signer:
  config:
    signer:
      watermark:
        type: postgres
        dsn_env: SIGNER_WATERMARK_DSN
        mode: enforce
      backends:
        - name: cold
          type: sops
          path: /etc/bursa/signer/sops-keys
      callers:
        - subject: dingo-operator
          keys: ["<cold key hash>"]
          opcerts:
            - key: "<cold key hash>"
              kes_vkeys: ["<staged KES verification key>"]
      keys:
        - hash: "<cold key hash>"
          backend: cold
          allowed_requests: ["opcert"]
  tls:
    secretName: bursa-signer-tls
    clientCASecretName: bursa-signer-client-ca
  sopsKeys:
    secretName: bursa-signer-cold-keys
  ageKey:
    secretName: bursa-signer-age
  extraEnv:
    - name: SIGNER_WATERMARK_DSN
      valueFrom:
        secretKeyRef:
          name: bursa-signer-watermark
          key: dsn
```

Do not move an active signer from `file` to PostgreSQL by repointing it: Bursa
does not import watermark history, so the runbook's controlled cutover applies.

`signer.networkPolicy` restricts ingress to the signer port and, optionally,
egress to the watermark database, custody backends and DNS.

| Value | Default | Purpose |
| --- | --- | --- |
| `signer.config` | `{}` | Signer config file contents, passed through |
| `signer.port` | `8090` | Signer HTTPS port, which also serves `/healthz` and `/readyz` |
| `signer.tls.secretName` | empty | Server certificate Secret; required |
| `signer.tls.clientCASecretName` | empty | CA Secret that enables mTLS client authentication |
| `signer.sopsKeys.secretName` | empty | Secret of SOPS-encrypted `*.json` key files |
| `signer.ageKey.secretName` | empty | Secret holding the age identity for SOPS decryption |
| `signer.extraEnv` | `[]` | Extra environment, such as the watermark DSN from a `secretKeyRef` |
| `signer.extraVolumes` / `signer.extraVolumeMounts` | `[]` | Extra volumes, such as a watermark PVC |
| `signer.networkPolicy.enabled` | `false` | Create a NetworkPolicy; `from` must list a peer |

## KES agent client authorization

`mode: kes-agent` requires Bursa 0.26.0 or newer. Remote signing and control
sessions need a verified client TLS certificate that the selected profile's
role list names, by public key or by CommonName. Set `kesAgent.tls.secretName`
(the listener's `tls.crt` and `tls.key`) and the client issuer's CA: either
`kesAgent.tls.clientCASecretName` (a Secret with `ca.crt`) or
`kesAgent.tls.clientCAConfigMapName`, not both. Plaintext or TLS without client
verification cannot admit remote sessions.

Configure each producer's public-key fingerprint in its profile:

```yaml
mode: kes-agent
kesAgent:
  tls:
    secretName: kes-agent-tls
    clientCASecretName: producer-client-ca
  config:
    kes_agent:
      store:
        type: postgres
        dsn_env: KESAGENT_PG_DSN
      profiles:
        - name: preview-pool
          cold_vkey_hex: "<pool cold verification key, hex>"
          system_start: "2022-10-25T00:00:00Z"
          slots_per_kes_period: 129600
          sign_client_spki_sha256: ["<producer client SPKI SHA-256, 64 hex characters>"]
  extraEnv:
    - name: KESAGENT_PG_DSN
      valueFrom:
        secretKeyRef:
          name: kes-agent-store
          key: dsn
```

Compute a client's fingerprint with
`openssl x509 -in client.crt -pubkey -noout | openssl pkey -pubin -outform DER | openssl dgst -sha256`.
Add `control_client_spki_sha256` only for clients permitted to install or rotate
keys. Control permission grants no signing permission. A profile can be
control-only or have no remote clients; the chart requires at least one
authorized role across all profiles.

### Clients named by CommonName

A public-key pin changes whenever the client renews its key. With Bursa 0.33.0
or newer, a profile can list certificate CommonNames instead, or list both; a
match in either admits the client:

```yaml
kesAgent:
  tls:
    secretName: kes-agent-tls
    clientCAConfigMapName: kes-client-ca
  config:
    kes_agent:
      profiles:
        - name: preview-pool
          # ...
          sign_client_common_names: ["producer-a"]
          control_client_common_names: ["kes-rotator"]
```

The certificate subject must be exactly one CommonName with no other attribute
(`O`, `OU` and so on); subject alternative names are not consulted, and
matching is case-sensitive. Any certificate the client CA issues with a listed
CommonName is admitted, so use a CA that issues only these clients'
certificates, and keep other CAs, including public ones, out of the bundle.

### Single-profile and environment forms

For a single profile without `profiles`, put the role lists directly under
`kes_agent`. The runtime also reads each list from the environment, from
`environment` or `kesAgent.extraEnv`, including `valueFrom` references:
`KESAGENT_SIGN_CLIENT_SPKI_SHA256`, `KESAGENT_CONTROL_CLIENT_SPKI_SHA256`,
`KESAGENT_SIGN_CLIENT_COMMON_NAMES` and `KESAGENT_CONTROL_CLIENT_COMMON_NAMES`,
or the same names prefixed with `BURSA_KESAGENT_`, such as
`BURSA_KESAGENT_KESAGENT_SIGN_CLIENT_SPKI_SHA256`.
Do not combine these global lists with `profiles`.

### TLS renewal

The agent refuses a TLS key that is a symlink or that its group can read, which
is how a Secret volume presents it, so the chart copies the certificate and key
to a memory volume with mode `0400`. The `kes-agent-tls-reload` container
compares the Secret with that copy every 30 seconds and replaces the copy when
the Secret changes. Bursa 0.33.0 and newer serve the new certificate from the
next handshake, without a restart and without closing established sessions; an
older version needs a restart. The delay is the kubelet's Secret sync time plus
up to 30 seconds. With `kesAgent.tls.reloadSidecar.enabled: false`, restart the
Deployment after each renewal.

A renewal that also changes the private key changes the agent's public key.
Producers that pin the agent's public key, and signer `kes_agents` grants for an
agent that attests with its TLS key, then refuse the agent until they are
updated. Renew on the same key (cert-manager
`privateKey.rotationPolicy: Never`), or add the new pin before renewing.

The client CA is mounted as a directory, so Bursa 0.33.0 and newer also load an
updated Secret or ConfigMap without a restart. To replace the CA, publish a
bundle with the old and new CA, reissue the client certificates, then remove the
old CA. The bundle may hold only certificates.

The age identity is read once: restart the Deployment after rotating its Secret.

| Value | Default | Purpose |
| --- | --- | --- |
| `kesAgent.tls.secretName` | empty | Listener certificate Secret (`tls.crt`, `tls.key`); required |
| `kesAgent.tls.clientCASecretName` | empty | Secret with the client CA in `ca.crt`; this or `clientCAConfigMapName` is required |
| `kesAgent.tls.clientCAConfigMapName` | empty | ConfigMap with the client CA, such as a trust-manager Bundle target |
| `kesAgent.tls.clientCAConfigMapKey` | `ca.crt` | Key of the CA bundle in that ConfigMap |
| `kesAgent.tls.reloadSidecar.enabled` | `true` | Run the container that copies a renewed certificate and key to the agent |
| `kesAgent.tls.reloadSidecar.resources` | 5m CPU, 8Mi memory; 32Mi limit | Resources of that container |
| `kesAgent.copyImage` | pinned `busybox` | Image of the init container and the reload container |

## KES agent guard store

The agent must not lose its record of signed slots, so the chart accepts three
guard stores.

- `kes_agent.store.type: postgres` is shared by any number of replicas.
  `guard_file` must be unset.
- `kes_agent.store.type: file` (the default when `store` is unset) keeps one
  guard file per profile, or `kes_agent.guard_file` when `profiles` is unset.
  It is limited to a single agent: `replicaCount: 1`,
  `updateStrategy.type: Recreate`, and every guard file an absolute path under
  the `mountPath` of a writable `kesAgent.extraVolumeMounts` entry whose
  `kesAgent.extraVolumes` entry is a `persistentVolumeClaim`. The deepest
  mount containing the path is the one checked, and a path under a mount the
  chart creates (`/run/bursa/kes-agent`, `/tmp`) is refused. Rendering fails
  otherwise. `age_recipients`, `kesAgent.ageIdentity` and `store.dsn_env` need
  `postgres` (`sqlite` takes the age settings, not `store.dsn_env`).
- `kes_agent.store.type: sqlite` keeps the guard, and with `age_recipients`
  and `kesAgent.ageIdentity` the sealed KES key, in the file at `store.path`,
  so the key survives a restart. It has the `file` store's limits, with
  `store.path` in place of `guard_file`, which must be unset; `store.dsn_env`
  and a path containing `?` are refused. The age settings are optional, but
  set both or neither.

```yaml
mode: kes-agent
replicaCount: 1
updateStrategy:
  type: Recreate
kesAgent:
  config:
    kes_agent:
      store:
        type: file
      profiles:
        - name: preview-pool
          cold_vkey_hex: "<pool cold verification key, hex>"
          system_start: "2022-10-25T00:00:00Z"
          slots_per_kes_period: 129600
          guard_file: /var/lib/bursa/kes-agent/preview-pool.guard
          sign_client_spki_sha256: ["<producer client SPKI SHA-256, 64 hex characters>"]
  tls:
    secretName: bursa-kes-agent-tls
    clientCASecretName: bursa-kes-agent-client-ca
  extraVolumes:
    - name: guard
      persistentVolumeClaim:
        claimName: kes-agent-guard
  extraVolumeMounts:
    - name: guard
      mountPath: /var/lib/bursa/kes-agent
```

The SQLite store on the same volume:

```yaml
mode: kes-agent
replicaCount: 1
updateStrategy:
  type: Recreate
kesAgent:
  config:
    kes_agent:
      store:
        type: sqlite
        path: /var/lib/bursa/kes-agent/agent.db
        age_recipients: ["<this release's age recipient>"]
      profiles:
        - name: preview-pool
          cold_vkey_hex: "<pool cold verification key, hex>"
          system_start: "2022-10-25T00:00:00Z"
          slots_per_kes_period: 129600
          sign_client_spki_sha256: ["<producer client SPKI SHA-256, 64 hex characters>"]
  ageIdentity:
    secretName: bursa-kes-agent-age
  # tls, extraVolumes and extraVolumeMounts as above
```

The agent creates the database with mode `0600` and refuses it, or a `-wal`,
`-shm` or `-journal` file beside it, once its group or other users can access
it. It does not create the directory, so put `store.path` directly under the
`mountPath`. With the `sqlite` store the chart sets
`fsGroupChangePolicy: OnRootMismatch`: under the default policy the kubelet
adds group read and write to every file on the volume at each mount, and the
agent would refuse its database after the first restart. The kubelet skips
that while the volume root keeps the `fsGroup`, the setgid bit and group
`rwx` it set on the first mount, so leave the root's mode alone. A volume
whose CSI driver applies the `fsGroup` itself may ignore the policy.

`kesAgent.networkPolicy` restricts ingress to the attested listener port. When
the metrics listener is not loopback, a second rule admits the metrics port.

| Value | Default | Purpose |
| --- | --- | --- |
| `kesAgent.extraVolumes` / `kesAgent.extraVolumeMounts` | `[]` | Extra volumes, such as the guard PVC |
| `kesAgent.networkPolicy.enabled` | `false` | Create a NetworkPolicy for `kes-agent` mode |
| `kesAgent.networkPolicy.from` | `[]` | Peers admitted to the attested listener; empty admits any source |
| `kesAgent.networkPolicy.metricsFrom` | `[]` | Peers admitted to the metrics port; empty admits any source |

## KES agent metrics

In `kes-agent` mode the metrics listener, which also serves `/healthz` and
`/readyz`, binds `kesAgent.metricsAddress` on `kesAgent.metricsPort`. It binds
loopback by default. Set the address to `0.0.0.0` to let Prometheus scrape it:
the container then exposes a `metrics` port and `podMonitor.enabled: true` is
accepted. A non-loopback address needs Bursa 0.26.0 or newer.

```yaml
mode: kes-agent
image:
  tag: "0.26.0"
kesAgent:
  metricsAddress: "0.0.0.0"
podMonitor:
  enabled: true
```

| Value | Default | Purpose |
| --- | --- | --- |
| `kesAgent.metricsAddress` | `127.0.0.1` | Metrics bind host, without a port |
| `kesAgent.metricsPort` | `8082` | Metrics port; the readiness probe needs it, so it cannot be 0 |
| `podMonitor.enabled` | `false` | Create a PodMonitor; `kes-agent` mode with a non-loopback address only |
