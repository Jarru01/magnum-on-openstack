# Using a Cluster (kubectl + kubeconfig)

How users actually *work with* a finished cluster: fetch the kubeconfig (CLI or
Skyline), install kubectl, wire it up on Windows/Linux, and (when the single master
FIP isn't routable) reach the cluster through a DNAT. The **default and only
required** access path is: Skyline → download kubeconfig → local `kubectl`. No
OpenStack CLI, no SSH, no manual fixes.

> Companion: [`kubernetes-dashboard.md`](kubernetes-dashboard.md) for the web UI.

---

## 1. Getting the kubeconfig (two equivalent paths)

### Path A — Skyline dashboard (recommended for users)

Skyline's Container Infra UI is the main access path: cluster management **and**
kubeconfig retrieval are both supported from the dashboard.

| Action | Supported |
|---|---|
| Create cluster | Yes |
| List/view clusters | Yes |
| Resize cluster | Yes |
| Delete cluster | Yes |
| **Download kubeconfig** | Yes |
| **Deploy workloads (kubectl)** | No, use the downloaded kubeconfig with local `kubectl` |

Full flow: create the cluster under **Container Infra** (uses the public golden
template), open its detail view, click **Download kubeconfig**, then use the file
locally with kubectl:

```bash
# Option A — point kubectl at the downloaded file directly (any filename works):
kubectl --kubeconfig C:\Users\<you>\Downloads\<cluster>-kubeconfig.yaml get nodes

# Option B — make it the default so plain `kubectl` works (kubectl auto-loads ~/.kube/config):
Copy-Item C:\Users\<you>\Downloads\<cluster>-kubeconfig.yaml $HOME\.kube\config
kubectl get nodes
```

The download already *is* a kubeconfig (`kind: Config`) — no conversion needed; the
filename doesn't matter.

> **Gotcha (Option B):** the file **must** be named exactly `config` in `~/.kube\`.
> kubectl silently ignores e.g. `config.yaml` there (`kubectl config get-contexts`
> shows empty, `kubectl config current-context` errors "not set"). Rename and it
> works immediately.

### Path B — OpenStack CLI

```bash
source <your-project>-openrc.sh
openstack coe cluster config <cluster> --dir ~/kubeconfig
export KUBECONFIG=~/kubeconfig/config
kubectl get nodes
```

Requires `python-openstackclient` + `python-magnumclient` + credentials, and
produces the same kind of kubeconfig the dashboard download returns.

### Who is allowed to download

Both paths use magnum's certificates API: `GET /v1/certificates/<cluster>` returns
**only the cluster CA**; the client then generates a key + CSR
(`CN=admin, O=system:masters`) and has magnum sign it (`POST /v1/certificates`,
`certificate:create`). Both calls are gated to the cluster **creator** (or a cloud
administrator) — a plain `member` gets a 403 "Policy doesn't allow certificate:get".
Clusters are **one per owner**: each user downloads the kubeconfig of the cluster
they created. Do not grant `admin` for this — in magnum it is cloud-wide, not
project-scoped. Workflow + options: see the permission model in
[`golden-cluster-template.md`](../Magnum/golden-cluster-template.md).

### Key properties of the kubeconfig users get

* The artifact embeds the cluster CA + a client certificate signed by that CA for a
  freshly generated key — kubectl validates TLS as-is against the master FIP, and
  cert-mode auth grants `CN=admin, O=system:masters` (full cluster-admin).
* The client certificate is valid for `[x509] term_of_validity` (default 1825
  days) and magnum offers no revocation for it. Do **not** shorten
  `term_of_validity` as a mitigation — the same setting also governs the cluster
  CA, node certificates and the conductor certificate. The only way to invalidate
  issued kubeconfigs is CA rotation (`openstack coe ca rotate <cluster>`).
  Tested on the reference cloud (2026-12):
  * old client certificates are rejected with `401 Unauthorized` (even with server
    verification disabled); freshly downloaded kubeconfigs (CLI and Skyline) work;
  * the control-plane services and all Deployments/DaemonSets are restarted —
    expect a ~2 min API outage for in-cluster clients;
  * ServiceAccount signing keys are **not** changed, so ServiceAccount tokens stay
    valid;
  * it needs the rotate fragment fix from
    [`fix-flannel-final.py`](../Magnum/fix-flannel-final.py) — without it the
    master script fails on the non-existent `calico-node` DaemonSet, the worker
    keeps the old CA and goes `NotReady`;
  * **run it as the cluster creator.** With the `policy.d` override
    ([`magnum-fixes-and-maintenance.md`](../OpenStack/magnum-fixes-and-maintenance.md)
    §1, issue 6) other project members get 403. Without it, a rotation by another
    project member (or an admin) makes Heat regenerate the stack trust, and the nodes' completion
    signals then fail (`Attempt to use stored_context with no user_creds`) — the
    cluster sits in `UPDATE_IN_PROGRESS` until the stack timeout and the worker is
    never rotated;
  * it needs the creator's trust to be valid. Once the creator has lost their
    roles the rotation fails immediately (`UPDATE_FAILED`); magnum has already
    replaced the CA in its store, so new kubeconfigs no longer work while the
    departed creator's old one still does — and the cluster cannot even finish
    deleting until the creator's role is restored. Rotate (or delete) **before**
    removing a creator's roles.
* Users **never** receive the node SSH key (`magnum-k8s.pem`) — node-level access
  stays admin/operator-only.
* For access tied to the OpenStack identity, the in-cluster `k8s-keystone-auth`
  webhook accepts Keystone tokens — verified end to end, see "Keystone-token
  access" below. Default remains the admin cert.

### Giving team members access (ServiceAccounts, verified)

Only the cluster creator can download a kubeconfig, so the creator lets other team
members in **inside Kubernetes**: each member gets their own namespace, a
ServiceAccount bound to a ClusterRole (default `edit`) and a kubeconfig carrying that
ServiceAccount's token. [`team-access/add-member.sh`](team-access/add-member.sh) does
all of it idempotently, run with the creator's admin kubeconfig:

```bash
export KUBECONFIG=<path-to-your-admin-kubeconfig>
Kubernetes/team-access/add-member.sh jano > jano-kubeconfig.yaml   # send this file to jano
kubectl -n jano delete rolebinding jano-edit   # revoke access immediately
kubectl delete namespace jano                  # remove the member and their workloads
```

Verified on the reference cloud (2026-12, with the same manifest the script applies):

* the member works in their own namespace and gets `403` for other namespaces,
  nodes and namespace listing; `edit` cannot change RBAC;
* deleting the RoleBinding revokes access on the next request; deleting the
  ServiceAccount (or the namespace) invalidates its token within seconds;
* a **CA rotation does not revoke** the member's token (ServiceAccount signing keys
  are unchanged) — rerun the script (or
  [`team-access/member-kubeconfig.sh`](team-access/member-kubeconfig.sh) `<name>`)
  and send the new kubeconfig, which carries the new cluster CA;
* the Secret-based token has no expiry. `kubectl create token --duration=720h`
  issued a token valid for the full 720 h (`--service-account-max-token-expiration`
  is not set by magnum).

Trade-offs: the member is identified only by the ServiceAccount name (no OpenStack
identity), leaving the OpenStack project does not revoke cluster access — delete
the RoleBinding as well — and `edit` lets the member read Secrets in their own
namespace, so give every member their own namespace and never bind
`cluster-admin`.

> **Namespaces separate trusted team members only.** Magnum's heat-driver
> clusters start the API server with a fixed `--admission-control` list that does
> **not** include `PodSecurity` (nor any audit logging). Anyone who may create pods
> — a ServiceAccount member with `edit`, or `k8s_developer` with Keystone tokens —
> can run a privileged pod with `hostPath: /`, and with a toleration even on the
> master. Verified on the reference cloud (2026-12-21): such a pod from an `edit`
> member ran on the master and could see `/etc/kubernetes/certs` (including
> `admin.key`), i.e. full cluster-admin is reachable; a
> `pod-security.kubernetes.io/enforce=restricted` namespace label had no effect.
> Use this model for teams whose members trust each other, not to isolate
> untrusted users. A possible fix (untested) is adding `PodSecurity` to the
> `admission_control_list` label when the cluster is created — the CLI rejects the
> comma-separated value, so the template would have to be created through the API —
> or a policy engine (Kyverno, Gatekeeper) via the enabled
> `ValidatingAdmissionWebhook`.

**A whole team with resource limits: the Helm chart.**
[`helm/team-access`](helm/team-access) creates the same objects for every member in
a list, plus a `ResourceQuota` and a `LimitRange` per namespace (defaults sized for
2 vCPU / 2 GB nodes, see `values.yaml`):

```bash
cat > team.yaml <<'EOF'
members:
  - name: jano
  - name: fero
    role: view          # default: edit
    quota:
      pods: "3"         # merged over the default quota
EOF
helm install team Kubernetes/helm/team-access -n default -f team.yaml
Kubernetes/team-access/member-kubeconfig.sh jano > jano-kubeconfig.yaml
# remove a member: delete them from team.yaml and run helm upgrade
#   (their namespace and everything in it is deleted)
helm upgrade team Kubernetes/helm/team-access -n default -f team.yaml
```

Verified on the reference cloud (2026-12-21, Helm 3.13.3): `add-member.sh` end to
end (rerun is a no-op and prints the same kubeconfig; `cluster-admin` and invalid
names are refused); with the chart, a 6-replica Deployment stopped at 4 pods on
`exceeded quota … limits.cpu`, the `view` member could list but not create and
could not read the other member's namespace, and removing a member with
`helm upgrade` deleted their namespace and invalidated their token.

> **Keep kubeconfigs private:** `openstack coe cluster config` writes the admin
> kubeconfig group- and world-readable (Helm warns about it). Run
> `chmod 600 <dir>/config`, and do the same with the member kubeconfigs.

### Keystone-token access (verified, optional)

An alternative to ServiceAccounts that uses the **OpenStack identity**: every
Magnum cluster already runs the `k8s-keystone-auth` webhook (label
`keystone_auth_enabled`, default on). It validates Keystone tokens and maps the
user's role **in the cluster's project** to Kubernetes permissions (ConfigMap
`kube-system/k8s-keystone-auth-policy`, rendered from the magnum charm's
`keystone_auth_default_policy.json`):

| Keystone role in the project | In the cluster |
|---|---|
| `k8s_admin` | everything |
| `k8s_developer` | full access to common resources in every namespace except `kube-system`; read RBAC and nodes; create/update CertificateSigningRequests |
| `k8s_viewer` | read common resources (**including Secrets**) outside `kube-system`; read RBAC and nodes |
| none (`member` only) | nothing (`403`) |

**Cloud admin, once:** create the roles, then grant them per user:

```bash
openstack role create k8s_admin; openstack role create k8s_developer; openstack role create k8s_viewer
openstack role add --project <project> --user <user> k8s_developer
openstack role remove --project <project> --user <user> k8s_developer   # revoke
```

**Kubeconfig (no secrets inside, can be shared with the whole team):**
[`keystone-access/keystone-kubeconfig.sh`](keystone-access/keystone-kubeconfig.sh)
builds it from the cluster's API address and CA. Reading the CA needs
`certificate:get`, i.e. the cluster creator runs it and shares the file — or, to
let every project member build it themselves, add this rule to the `policy.d`
file (the CA is public data; the admin cert stays creator-only because
`certificate:create` is unchanged):

```yaml
"certificate:get": "rule:admin_or_owner or rule:cluster_user"
```

**Each user:**

1. create an application credential (Skyline/Horizon → Identity → Application
   Credentials, or `openstack application credential create kubectl`);
2. install `kubectl` and `client-keystone-auth` — the last release that ships the
   binary is cloud-provider-openstack
   [v1.23.0](https://github.com/kubernetes/cloud-provider-openstack/releases/tag/v1.23.0)
   (`client-keystone-auth` inside the `cloud-provider-openstack-v1.23.0-<os>-amd64`
   archive; newer releases only publish container images);
3. export the credential and use kubectl as usual:

```bash
export OS_AUTH_URL=https://<keystone-public>:5000/v3
export OS_APPLICATION_CREDENTIAL_ID=<id> OS_APPLICATION_CREDENTIAL_SECRET=<secret>
kubectl --kubeconfig <cluster>-keystone.yaml get pods
```

Verified on the reference cloud (2026-12-21, webhook v1.18.0, client v1.23.0,
Kubernetes 1.26.8): the webhook trusts the cloud CA out of the box
(`--keystone-ca-file /etc/kubernetes/ca-bundle.crt`); `k8s_developer` worked
everywhere but `kube-system` and could not create a `cluster-admin` binding;
`k8s_viewer` could read but not write; a project `member` without a `k8s_*` role
got `403`; the API server saw the real user name (`User "t9-b"`). Removing the
role revoked access **within 1 s** (client-keystone-auth requests a new token for
every command, so the API server's auth cache does not apply); deleting the
application credential revoked it immediately. A project member built a working
kubeconfig with the `certificate:get` rule above, while `openstack coe cluster
config` still failed for them on `certificate:create`. The script itself was
tested with the creator's CLI environment.

> **Security caveat:** the webhook policy lets `k8s_developer` update
> CertificateSigningRequests, and Magnum clusters lack the `CertificateApproval` /
> `CertificateSigning` / `CertificateSubjectRestriction` admission plugins. In the
> test a `k8s_developer` **approved** a CSR for `O=system:masters`; no certificate
> was issued only because the golden template leaves `cert_manager_api` off (no
> `--cluster-signing-*` flags on the controller manager). Keep `cert_manager_api`
> off, or remove `certificateSigningRequests` from the developer rule in
> `k8s-keystone-auth-policy`. Note also that `k8s_viewer` can read Secrets, and
> that `k8s_developer` can create pods, so the missing `PodSecurity` plugin (see
> "Namespaces separate trusted team members only" above) applies here too.

Compared with ServiceAccounts: access follows project membership (no per-member
work in the cluster, real identity, near-instant revocation), but a role applies to
the whole cluster (no per-member namespaces or quotas) and users need
`client-keystone-auth` plus an application credential. A Skyline button issuing
this kubeconfig (CA read via a service account) would be a convenience on top; it
is not built.

---

## 2. Installing kubectl

**Linux (apt, pinned to the cluster's minor version, e.g. v1.26):**

```bash
sudo apt-get update && sudo apt-get install -y apt-transport-https ca-certificates curl
curl -fsSL https://pkgs.k8s.io/core:/stable:/v1.26/deb/Release.key | sudo gpg --dearmor -o /etc/apt/keyrings/kubernetes-apt-keyring.gpg
echo "deb [signed-by=/etc/apt/keyrings/kubernetes-apt-keyring.gpg] https://pkgs.k8s.io/core:/stable:/v1.26/deb/ /" | sudo tee /etc/apt/sources.list.d/kubernetes.list
sudo apt-get update && sudo apt-get install -y kubectl
```

**Windows (winget or scoop):**

```powershell
winget install Kubernetes.kubectl
# or: scoop install kubectl
```

---

## 3. Wiring it up (no env var needed)

kubectl auto-checks `~/.kube/config`:

**Linux:**
```bash
mkdir -p ~/.kube
cp ~/kubeconfig/config ~/.kube/config   # or the Skyline download
```

**Windows (PowerShell):**
```powershell
mkdir -Force $HOME\.kube
Copy-Item "$HOME\Downloads\<cluster>-kubeconfig.yaml" "$HOME\.kube\config"
```

> The `KUBECONFIG` env var is only needed to switch between multiple clusters; for
> a single cluster `~/.kube/config` is all you need.

### Quick usage examples

```bash
kubectl run test-nginx --image=nginx:alpine
kubectl get pods -o wide           # shows node + IP
kubectl describe pod test-nginx    # full lifecycle events
kubectl exec test-nginx -- cat /etc/os-release
kubectl delete pod test-nginx
```

### Deploying applications with Helm (verified)

Helm 3 works against Magnum clusters as is, both with the admin kubeconfig and with
a team member's ServiceAccount kubeconfig (`edit` is enough: Helm keeps its release
records as Secrets in the member's own namespace). Use a Helm 3 release that
supports Kubernetes 1.26, e.g. 3.13. [`helm/demo-web`](helm/demo-web) is a minimal
example (nginx serving a page from a ConfigMap):

```bash
helm install web Kubernetes/helm/demo-web --set service.type=LoadBalancer --set message="Hello"
kubectl get svc web -w                     # wait for the floating IP
helm upgrade web Kubernetes/helm/demo-web --reuse-values --set message="Second version"
helm history web
helm rollback web 1
helm uninstall web                         # also deletes the Octavia load balancer
```

Verified on the reference cloud (2026-12-21) as a team member with `edit`: the
release installed into the member's namespace, Octavia assigned a floating IP in
~3 min and the page answered; `upgrade` rolled the pods to the new page, `rollback`
restored the first one and `uninstall` removed the service together with its load
balancer. The member's quota counted the service (`services.loadbalancers 1/1`).
Without Octavia use `--set service.type=NodePort` or `kubectl port-forward`.

### Autoscaling & metrics (verified)

`magnum-metrics-server` is deployed by default, so `kubectl top nodes` / `kubectl top
pods` return real numbers and HorizontalPodAutoscalers act on CPU. Verified
2026-09-10 on a fresh cluster: an HPA (`--cpu-percent=50 --min=1 --max=4`) scaled
`1→3` under load and back to `1` after the default 5-minute scale-down stabilization
window.

```bash
kubectl autoscale deployment <app> --cpu-percent=50 --min=1 --max=4
kubectl get hpa <app> -w
```

### Persistent storage (Cinder CSI, verified)

Clusters built from a template with `--volume-driver cinder` on a cloud with the
Cinder v3 API get the out-of-tree Cinder CSI driver: `cinder.csi.openstack.org`, a
controller Deployment on the master and a node-plugin DaemonSet. **Magnum does not
create a StorageClass** — reclaim policy and availability zone are site choices — so
create one **per cluster**.

Preflight:

```bash
kubectl get csidrivers                  # cinder.csi.openstack.org
kubectl get pods -A | grep csi          # csi-cinder-controllerplugin / csi-cinder-nodeplugin
kubectl get sc                          # empty on a new cluster
```

Create a StorageClass:

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: cinder-csi
provisioner: cinder.csi.openstack.org
parameters:
  availability: nova        # must match the Cinder availability zone
reclaimPolicy: Delete       # use Retain if volumes must outlive their PVCs
allowVolumeExpansion: true
```

Then a PVC + Pod test (save as `storage-test.yaml` and apply it):

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: test-pvc}
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: cinder-csi
  resources: {requests: {storage: 1Gi}}
---
apiVersion: v1
kind: Pod
metadata: {name: test-pvc-pod}
spec:
  containers:
  - name: c
    image: busybox:1.36
    command: ["sh","-c","echo ok > /data/x && cat /data/x && sleep 3600"]
    volumeMounts: [{name: v, mountPath: /data}]
  volumes: [{name: v, persistentVolumeClaim: {claimName: test-pvc}}]
```

Expected: PVC `Bound`, Pod `Running`, and the volume attaches to whichever node runs
the Pod:

```bash
kubectl get pvc test-pvc
kubectl get pod test-pvc-pod -o wide
kubectl exec test-pvc-pod -- cat /data/x     # prints: ok
openstack volume list                        # new pvc-<uuid> volume, in-use
```

Notes:

* `ReadWriteOnce` volumes attach to **one node at a time** — the node running the
  consuming Pod. Multiple Pods on that same node can share it.
* Node root disks stay **ephemeral** (image-backed); only PVCs (and, optionally, an
  `etcd_volume_size` etcd volume) live on Cinder. See
  [`../OpenStack/architecture-overview.md`](../OpenStack/architecture-overview.md)
  → Storage model.
* Deleting the PVC deletes the Cinder volume with `reclaimPolicy: Delete`; use a
  `Retain` StorageClass for data that must outlive its PVC.
* **Delete PVCs before deleting the cluster.** CSI-provisioned volumes are not Heat
  resources — `openstack coe cluster delete` only cleans up Octavia LBs, so a live
  PVC leaves an **orphaned `pvc-*` volume** in Cinder. After any cluster teardown,
  check `openstack volume list` and remove orphans.
* **Snapshots need extra install**: the CSI manifest ships the snapshotter sidecar
  but no snapshot CRDs/controller, so `VolumeSnapshot`s do not work out of the box.
  Use Cinder-native backups (`openstack volume backup create`) or install the
  snapshot CRDs + snapshot-controller yourself.
* **Multi-AZ clouds**: this example StorageClass binds `Immediate` with
  `availability: nova`. On a multi-AZ cloud use `volumeBindingMode:
  WaitForFirstConsumer` and match (or drop) the AZ — or set `ignore-volume-az=true`
  in the CSI cloud-config — otherwise a rescheduled pod can get stuck on attach.
* If the PVC stays `Pending`, inspect `kubectl describe pvc` and
  `kubectl -n kube-system logs deploy/csi-cinder-controllerplugin -c cinder-csi-plugin`;
  a common cause is a StorageClass `availability` that does not match the Cinder AZ.
* Verified 2026-10 on a Cinder-capable cloud (PVC `Bound` → Pod mounted → volume in
  Cinder and attached to the node in Skyline). Unavailable on the reference cloud
  (no Cinder) — see [`../OpenStack/limitations.md`](../OpenStack/limitations.md).

### External `LoadBalancer` services (Octavia, verified)

`openstack-cloud-controller-manager` (OCCM) turns any `type: LoadBalancer` Service
into an Octavia amphora load balancer: a VIP on the cluster's internal subnet plus a
floating IP on the external network. No extra OpenStack role is needed to
create/delete LB-backed Services.

> **Cloud prerequisite:** Octavia must be registered in the catalog
> (`openstack endpoint list --service octavia`). On clouds without Octavia,
> `LoadBalancer` Services stay `<pending>` and OCCM logs `Claiming to support
> LoadBalancer` without an endpoint to use — see
> [`../OpenStack/cloud-prerequisites.md`](../OpenStack/cloud-prerequisites.md) §3.

**Architecture — what it actually balances:** Octavia's pool members are the
**cluster nodes**, not the pods. Each member is a node's internal IP on the Service's
`NodePort`; `kube-proxy` on that node then forwards to one of the Service's pods:

```
client -> <floating-ip>:80 -> Octavia amphora (VIP, ROUND_ROBIN)
       -> node-ip:<nodePort> -> kube-proxy -> pod
```

Consequences:

* Adding/removing a cluster node updates the LB pool automatically; scaling pods
  does not (only kube-proxy's view changes underneath).
* By default **every** node is a member (masters included). Narrow it with the
  `node-selector` OCCM option, the `loadbalancer.openstack.org/node-selector`
  annotation, or the `node.kubernetes.io/exclude-from-external-load-balancers` label.
* `externalTrafficPolicy: Cluster` (default) lets any node forward to any pod; with
  `Local`, only nodes running a local pod serve traffic (client IP preserved) and the
  health monitor removes the rest.
* The health monitor (enabled in this cloud's OCCM config) probes the node port, so a
  failed node is drained after `monitor-delay` x `monitor-max-retries` (1 m x 3 here).

**Create, verify, clean up:**

```bash
# 1. a workload to expose
kubectl create deployment lb-test --image=nginx
kubectl expose deployment lb-test --port=80 --type=LoadBalancer

# 2. wait for the floating IP (first provision ~2-4 min while the amphora boots)
kubectl get svc lb-test -w          # EXTERNAL-IP: <pending> -> <floating-ip>

# 3. (optional, CLI) watch the Octavia LB; its name is
#    kube_service_<cluster-uuid>_<namespace>_<service>
openstack loadbalancer list         # PENDING_CREATE/OFFLINE -> ACTIVE/ONLINE

# 4. verify end-to-end
curl -s -o /dev/null -w '%{http_code}\n' http://<floating-ip>/     # expect 200
# lab topology: if the floating IP is not routable from your PC, run the curl from a
# cluster node instead (both returned 200 when verified)

# 5. cleanup — deleting the Service deletes the Octavia LB
kubectl delete svc lb-test
kubectl delete deployment lb-test
openstack loadbalancer list | grep lb-test || echo "LB removed"    # ~15-30 s
```

> Verified 2026-09-10 on a fresh 2-node cluster: the pool had 2 members (the nodes),
> the LB reached `ACTIVE`/`ONLINE`, served HTTP 200, and was removed with the Service.
>
> If OCCM keeps logging `Resource not found` delete retries after a Service is
> removed, clear its workqueue by restarting the pod:
> `kubectl -n kube-system delete pod -l k8s-app=openstack-cloud-controller-manager`.

### Master API/etcd load balancer (multi-master, verified 2026-10-04)

With `--master-lb-enabled`, Magnum creates **two** Octavia load balancers for the
cluster itself (separate from the OCCM-managed Service LBs above):

* **`api_lb`** — VIP on the cluster's private network **plus a floating IP**;
  listener TCP **6443**; pool members are the masters. Magnum's `api_address`
  (and the kubeconfig `server:`) becomes this LB's floating IP.
* **`etcd_lb`** — internal VIP only (**no floating IP**); listener TCP **2379**;
  pool members are the masters.

Verified 2026-10-04 on a **3-master / 2-worker** cluster (k8s 1.26):

* both LBs `ACTIVE`/`ONLINE`; the `api_lb` pool had **3 members (the masters),
  all `ONLINE`**; health monitors are TCP;
* `curl -k https://<lb-fip>:6443/healthz` → `ok`;
* workers' kubelet `server: https://<lb-vip>:6443`, masters' kubelet
  `https://127.0.0.1:6443` (local), kubeconfig `server:` = the LB floating IP;
* etcd formed **3 members** (one per master).

Verify with:

```bash
openstack coe cluster show <cluster> -f value -c master_lb_enabled -c api_address -c master_addresses
openstack loadbalancer list -f value -c name -c vip_address -c provisioning_status -c operating_status
openstack loadbalancer status show <api_lb-id>      # listeners/pools/members
openstack loadbalancer member list <api-pool-id>    # members ONLINE
curl -k https://<lb-fip>:6443/healthz               # ok
# on a master (etcd loopback is plain HTTP):
sudo podman exec etcd etcdctl --endpoints=http://127.0.0.1:2379 member list -w table
```

The TCP health monitor removes a failed master from rotation — **failover was not
tested** (by choice), but the wiring (3 members, monitor) is in place. Requires
Octavia in the cloud — see [`../OpenStack/cloud-prerequisites.md`](../OpenStack/cloud-prerequisites.md) §3.

---

## 4. SSH to cluster nodes (operator only)

```bash
ssh -i magnum-k8s.pem -o StrictHostKeyChecking=no core@<master-fip>
ssh -i magnum-k8s.pem -o StrictHostKeyChecking=no core@<worker-fip>
```

The private key (`magnum-k8s.pem`) is the only way in — do not lose it.

---

## 5. Reaching the cluster when the FIP is NOT routable (maas DNAT)

> **This section is specific to the reference cloud's topology.** Here the cluster
> FIPs are hidden behind the maas host, so the maas nft DNAT rule (plus the
> kubeconfig `server:`/flag edits below) is required to reach the API from a user
> PC. On production OpenStack with routable FIPs this entire section does **not**
> apply — users point kubectl at the master FIP directly and the downloaded
> kubeconfig works unmodified.

If the cluster master FIP can't be reached directly from the user's PC/VPN, expose
the API through the maas host's public IP with an nft DNAT rule. **maas uses nft,
not iptables.**

```bash
# on the maas host:
#   tcp dport 6767 dnat to <masterFIP>:6443
#   (table/chain names depend on the host's ruleset — check with `sudo nft list ruleset`)
sudo nft add rule inet nat PREROUTING tcp dport 6767 dnat to 198.51.100.10:6443
```

Then take the downloaded kubeconfig and edit only this part:

```yaml
clusters:
- cluster:
    # NO certificate-authority-data line here — kubectl ≥1.28 rejects "root
    # certificates file with the insecure flag"
    server: https://203.0.113.137:6767
    insecure-skip-tls-verify: true
  name: k8s-test
```

> **Faster** — do the same edit with two `kubectl config` commands instead of
> hand-editing the YAML (the downloaded cluster name is `k8s-test`):
> ```powershell
> $k = "$HOME\Downloads\<cluster>-kubeconfig.yaml"
> kubectl --kubeconfig $k config set-cluster k8s-test --server=https://203.0.113.137:6767 --insecure-skip-tls-verify=true
> kubectl --kubeconfig $k config unset clusters.k8s-test.certificate-authority-data
> ```
> `kubectl config` only edits the file locally (no cluster access).

Two gotchas that will otherwise bite:

1. **Filename:** kubectl only reads `~/.kube\config` (exact name). `config.yaml` is
   silently ignored — rename it to `config`.
2. **`insecure-skip-tls-verify: true` + a CA entry cannot coexist** — kubectl errors
   "specifying a root certificates file with the insecure flag is not allowed". Drop
   the CA line and keep the insecure flag; your **client cert/key still authenticate**
   (mutual TLS from your side), only the server identity check is waived.

Security caveat: `insecure-skip-tls-verify` means anyone who can MITM the path to
maas could impersonate the API server. Acceptable for a test setup; for production
prefer routing the real FIP over the VPN so the kubeconfig stays unmodified.

---

## 6. Production access model (user PCs, no SSH anywhere)

**The main access path — Skyline only:**

| Step | Tool | Requires |
|---|---|---|
| 1. Create/resize/delete cluster | Skyline → Container Infra | Skyline web URL (VPN reachable) |
| 2. Download kubeconfig | Skyline cluster detail view | Same |
| 3. Use the cluster | `kubectl` with the downloaded kubeconfig | Master FIP routable over VPN + `kubectl` installed |

Users need two things on their PC and nothing else: `kubectl` (a single binary,
match the cluster version) and routing to the cluster master FIP. No OpenStack CLI,
no `clouds.yaml`, no CA file copy.

**The OpenStack CLI is optional (admin/advanced use only):**

| Task | Talks to | Reachability needed |
|---|---|---|
| `kubectl` (work on a cluster) | master API `https://<FIP>:6443` | Cluster master FIP routable |
| `openstack coe cluster config` (manual kubeconfig) | keystone + **magnum** | Public endpoints for both routable |
| `openstack server/image/network ...` | catalog URLs | Matching public endpoints |

The cluster FIPs being routable **alone does not make the CLI work** — `openstack`
still needs to reach the control plane. This is only relevant if you choose to use
the CLI; the Skyline download path has no such dependency.

**What stays admin-only (correctly never on user PCs):**

* maas/controller SSH access
* Node SSH key `magnum-k8s.pem`
* Template/unit fixes (charm quirks — see `OpenStack/magnum-fixes-and-maintenance.md`)
* Octavia / cloud internals debugging
