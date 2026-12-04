# Magnum Fixes & Maintenance

The quirks that **recur on a fresh deployment** of the Bobcat-era magnum charm, the
canonical steps to fix them, and what survives what. The golden template +
`flannel-service.sh` patch eliminate the node-level fixes for new clusters; the
remaining unit-level fixes are small and well understood.

> For reboot/outage behaviour, see [`disaster-recovery.md`](disaster-recovery.md).

---

## 1. Template/unit-level fixes (magnum/0 unit)

| # | Issue | Trigger | Fix | Re-triggered by |
|---|---|---|---|---|
| 1 | Missing `vault:certificates` relation → no CA installed; keystone TLS fails (503) and clusters boot without the OpenStack CA | deploy omission | `juju integrate vault:certificates magnum:certificates` | never (relation persists) |
| 2 | Keystone auth renders `v2.0` paths (int-vs-string bug) | deploy (charm bug) | patch the render template — see canonical block below | `juju refresh` (re-apply patch) |
| 3 | `cluster-user-trust` defaults to false | deploy | `juju config magnum cluster-user-trust=true` | not re-triggered once set |
| 4 | `heat_stack_user` role missing | first cluster ever (one-time) | `openstack role create heat_stack_user` | never (additive) |
| 5 | All mysql-routers stale → read-only DB errors (500) on any write | deploy / DB failover / **reboot** | restart every `*-mysql-router.service` | DB primary change, **reboot** (see DR doc) |
| 6 | Charm `policy.json` lets **any project member** delete a cluster or rotate its CA, and **any member of any project** edit or delete a public cluster template | deploy (charm policy) | install `policy.d` overrides — see below | not re-triggered (charm does not manage `policy.d`) |

### Canonical fix block (issue 2)

Keystone publishes `api_version` as an **int**; the charm's keystone interface reads
it via `charms.reactive`'s `JSONUnitDataView` (JSON-decodes `"3"` → int `3`), while
the render template compares it to the string `"3"` → always renders `v2.0`. Patch
the template once so every render emits `v3`:

```bash
juju exec --unit magnum/0 -- sudo sed -i \
  's/identity_service.api_version == "3"/identity_service.api_version|string == "3"/' \
  /var/lib/juju/agents/unit-magnum-0/charm/templates/parts/keystone-authtoken
```

The patch survives reboots and re-renders (it lives in the charm's `templates/`
tree); it is lost on `juju refresh`/`upgrade-charm` — re-apply it (see §3). To fix the
already-rendered file immediately (or after a refresh wiped the patch):

```bash
juju exec --unit magnum/0 -- sudo sed -i s/v2.0/v3/g /etc/magnum/magnum.conf
juju exec --unit magnum/0 -- sudo systemctl restart magnum-api magnum-conductor
```

`cluster-user-trust` (issue 3) does not revert once set. The keystone template patch
persists until `juju refresh`/`upgrade-charm`; a sed on the rendered `magnum.conf`
alone is lost on the next re-render. (The old pre-TLS haproxy-backend bug is resolved by the TLS topology
the certificates relation enables — see [`disaster-recovery.md`](disaster-recovery.md).)

### Policy restrictions (issue 6)

The charm renders `/etc/magnum/policy.json` with legacy rules: `cluster:delete` is
`rule:deny_cluster_user` (anyone but the cluster's trustee) and
`certificate:rotate_ca` is `rule:admin_or_owner` (any role in the project). Cluster
templates are worse: magnum resolves a **public** template for every project
(`get_cluster_template_by_uuid/name` unions public templates), and
`clustertemplate:update` / `delete` are `rule:deny_cluster_user` — so a plain
`member` of **any** project can change the golden template, and delete it while no
cluster references it. Only flipping `public`/`hidden` is admin-only
(`clustertemplate:publish`). The charm has no `policyd-override` option, but
oslo.policy also loads `/etc/magnum/policy.d/`, which the charm does not touch.

[`../Magnum/policy.d/90-kis-restrict.yaml`](../Magnum/policy.d/90-kis-restrict.yaml)
restricts cluster delete and CA rotation to the creator or an admin
(`rule:admin_or_user`) and template update/delete to the owning project or an admin
(`rule:admin_or_owner`). Install it on every magnum unit (repeat for `magnum/1`, …
if `juju status magnum` shows more):

```bash
juju scp Magnum/policy.d/90-kis-restrict.yaml magnum/0:/tmp/
juju ssh magnum/0 -- 'sudo install -d -o root -g magnum -m 750 /etc/magnum/policy.d && sudo install -o root -g magnum -m 640 /tmp/90-kis-restrict.yaml /etc/magnum/policy.d/ && rm /tmp/90-kis-restrict.yaml && sudo cat /etc/magnum/policy.d/90-kis-restrict.yaml'
# roll back: juju ssh magnum/0 -- sudo rm -rf /etc/magnum/policy.d
```

No restart is needed. Tested on the reference cloud (2026-12):

- another project member gets `Policy doesn't allow cluster:delete` /
  `certificate:rotate_ca to be performed (HTTP 403)` and can still see the cluster;
  the creator can rotate and delete;
- a `member` of another project could rename, edit and **delete** a public template
  before the override, and gets `403` for all three after it; templates of the
  user's own project and cluster creation from public templates are unaffected;
- the file survived a `config-changed` hook with a `magnum-api` restart (charm refresh
  and package upgrade not tested — check it afterwards, see §3).

Consequence: when a cluster creator leaves, an admin deletes their clusters (only
the creator can still rotate the CA).

---

## 2. Node-level fixes (golden template + flannel patch)

| # | Issue | Status | How eliminated |
|---|---|---|---|
| 6 | Kubelet legacy `--network-plugin`, `--cni-*` flags | **ELIMINATED** | `container_runtime=containerd` in golden template |
| 7 | Kubelet missing `--container-runtime-endpoint` | **ELIMINATED** | `container_runtime=containerd` in golden template |
| 8 | Standalone containerd not running | **ELIMINATED** | `container_runtime=containerd` in golden template |
| 9 | kubelet restart after all patches | **ELIMINATED** | no patches needed |
| 10 | containerd `bin_dir` wrong | **ELIMINATED** | `container_runtime=containerd` in golden template |
| 11 | Flannel CNI plugins dead upstream image | **PATCHED (manual)** | `install-cni-plugins` uses the rancher mirror + `wget` of the standard plugins |
| 12 | Missing `flannel` binary in `/opt/cni/bin/` | **PATCHED (manual)** | `install-cni-plugins` copies `/flannel` from the rancher mirror image |

Issues 6–10 are fixed purely by the golden template's labels — the same labels the
driver exposes (`container_runtime`, `containerd_version`, `containerd_tarball_sha256`
in `drivers/heat/k8s_fedora_template_def.py`), so nothing is patched by hand.

### The flannel patch (issues 11–12) — why it is manual

The upstream fragment (`.../fragments/flannel-service.sh`) renders:

```yaml
image: ${_prefix}flannel-cni:${FLANNEL_CNI_TAG}      # _prefix = CONTAINER_INFRA_PREFIX or quay.io/coreos/
args:  ["/etc/kube-flannel/magnum-install-cni.sh"]   # copies /opt/cni/bin/*
```

with `flannel_cni_tag` default `v0.3.0`. The label **exists** as an override
(`flannel_cni_tag` / `container_infra_prefix`), but it is a dead end today — the
image is gone everywhere (checked 2026-09-10):

| Reference | Result |
|---|---|
| `quay.io/coreos/flannel-cni:v0.3.0` | 401 (repo gone) |
| `quay.io/coreos/flannel:v0.15.1` | 200 (daemon image still fine) |
| Docker Hub `coreos/flannel-cni` | 404 |
| `openstackmagnum/flannel-cni` | 404 |
| `quay.io/flannel/flannel-cni`, `docker.io/flannel/flannel-cni` | 401 / 404 |
| `docker.io/flannel/flannel-cni-plugin` | 200, but different name/layout (`/flannel`) |

So the fragment is patched in place. The script recognises four states:

1. **PRISTINE** — `image: ${_prefix}flannel-cni:${FLANNEL_CNI_TAG}` + `magnum-install-cni.sh`
2. **BUSYBOX** — `busybox:1.36` + inline `wget` of the standard plugins (no flannel
   binary → nodes `NotReady`)
3. **RANCHER_OLDARG** — rancher mirror image, but still the old
   `magnum-install-cni.sh` argument (intermediate)
4. **FINAL** — rancher mirror image + `cp /flannel /host/opt/cni/bin/flannel` +
   `wget` of the standard plugins

[`../Magnum/fix-flannel-final.py`](../Magnum/fix-flannel-final.py) recognises **all**
of these states and is idempotent: it patches PRISTINE / BUSYBOX / RANCHER_OLDARG →
FINAL, is a no-op when already FINAL, refuses to write on an unrecognised state
(exit 2), backs the file up first and restores it if post-write validation fails.

```bash
juju scp Magnum/fix-flannel-final.py magnum/0:/tmp/
juju ssh magnum/0 -- sudo python3 /tmp/fix-flannel-final.py [--dry-run]
```

> **When it is lost:** the fragment lives in the **magnum apt package**
> (`python3-magnum`), so it is reverted whenever that package is (re)installed —
> i.e. an OpenStack upgrade, not merely `juju refresh`. Re-run the script after an
> upgrade (`--dry-run` first if you want to see the change).
>
> **When it matters:** only for **new** cluster builds — the manifest is rendered
> per node at bootstrap. Running clusters are unaffected.

> The driver source path lives in the magnum package at
> `/usr/lib/python3/dist-packages/magnum/`.

### CA rotation fragment (`rotate-kubernetes-ca-certs-master.sh`)

The same script also fixes the CA-rotation fragment. Its last step is an
unconditional `kubectl patch daemonset -n kube-system calico-node` under
`set -eu -o pipefail`; with Flannel there is no `calico-node`, so the master part of
`openstack coe ca rotate` exits 1 *after* the master certificates were replaced, the
worker part never runs, the worker keeps the old CA and goes `NotReady`. The fix runs
the patch only when the DaemonSet exists (states **PRISTINE** → **FINAL**, same
safety rules as above). It lives in the same package, so it is lost and re-applied
together with the flannel fix. `--only flannel|rotate` limits a run to one fragment.

Tested on the reference cloud: with the fix, a rotation **started by the cluster
creator** finished as `UPDATE_COMPLETE` in ~5 min with both nodes `Ready`. A rotation
started by another user still hangs in `UPDATE_IN_PROGRESS` — Heat
(`deferred_auth_method = trusts`) regenerates the stack trust for the new user and
then rejects the nodes' signals (`Attempt to use stored_context with no user_creds`).
See [`../Kubernetes/k8s-cluster-usage.md`](../Kubernetes/k8s-cluster-usage.md) for
the effect on kubeconfigs.

### What survives what

| Fix | Survives reboot | Survives node replace | Survives charm refresh / pkg upgrade |
|---|---|---|---|
| Golden template labels | N/A (template) | N/A | yes (template) |
| Flannel init container (rancher + wget) | ✓ (etcd) | ✓ (re-scheduled) | **re-patch** (magnum pkg) |
| Flannel binary on nodes | ✓ (init container re-runs) | ✓ (init container re-runs) | ✓ (if fragment patched) |
| CA-rotation fragment (guarded `calico-node` patch) | ✓ | N/A (magnum unit) | **re-patch** (magnum pkg) |
| `cluster-user-trust=true` (juju config) | ✓ | ✓ | ✓ |
| `heat_stack_user` role | ✓ | ✓ | ✓ |
| Vault CA via `vault:certificates` relation | ✓ | ✓ | ✓ |
| Keystone-v3 template patch (issue 2) | ✓ (charm dir) | ✓ | **re-patch** (charm) |
| `policy.d` overrides (issue 6) | ✓ | N/A (magnum unit) | ✓ on `config-changed`; refresh/pkg upgrade untested — **verify** |
| Golden cluster template (magnum DB) | ✓ | ✓ | ✓ |

---

## 3. Remaining manual work after charm refresh / magnum package upgrade

```bash
# 1. re-patch flannel-service.sh and rotate-kubernetes-ca-certs-master.sh on
#    magnum/0 (idempotent; no-op if already final). Both fragments live in the
#    python3-magnum package, so an OpenStack package upgrade reverts them — a
#    charm-only refresh does not. See §2.
juju scp Magnum/fix-flannel-final.py magnum/0:/tmp/
juju ssh magnum/0 -- sudo python3 /tmp/fix-flannel-final.py --dry-run
juju ssh magnum/0 -- sudo python3 /tmp/fix-flannel-final.py

# 2. re-apply the keystone-v3 template patch and, if the rendered file is stale,
#    the v2.0→v3 sed (see §1 canonical block)
# 3. verify cluster-user-trust persisted:
juju config magnum | grep cluster-user-trust   # expect: cluster-user-trust: "true"
# 4. verify the policy overrides are still in place (see §1, issue 6):
juju ssh magnum/0 -- sudo cat /etc/magnum/policy.d/90-kis-restrict.yaml
```

---

## 4. Skyline Container Infra fixes (two upstream bugs)

**Fix A — nginx config missing `container_infra` proxy location.** Skyline's nginx
is generated from the keystone catalog at charm render time. After deploying a new
service, or after a service's endpoint changes scheme (e.g. HTTP→HTTPS when magnum
joins the certificates relation), regenerate on **every** Skyline unit — the config
is per-unit, so a leader-only run leaves the other units stale:

```bash
for u in $(juju status skyline --format=json | jq -r '.applications.skyline.units | keys[]'); do
  juju run "$u" regenerate-nginx
done
# hard-refresh the browser after
```

**Fix B — upstream skyline-console JS bug (Create Cluster page error).**
`checkVolumeQuota()` destructures `cinderQuota` without a fallback; when Cinder is
absent the destructuring `{left:l=0}=r` throws (surfaces as *"Error, Unable to get
Data"*):

```javascript
// Before (broken):  {left:l=0}=r;
// After (fixed):    {left:l=0}=r||{};
```

Apply to all occurrences in the minified JS on each Skyline unit, then remove stale
`.gz` companions so nginx serves the patched files.

---

## 5. Upgrading the Fedora CoreOS image (security updates)

> **Scope:** only **FCOS 38.x point releases** are drop-in with this heat driver. A
> newer major (tested: FCOS 44) boots only with package shims that this repository
> deliberately does not maintain — see [`limitations.md`](limitations.md) §2.

New clusters can boot a newer FCOS image; existing clusters are **not affected** —
only new clusters use the updated template. No CA baking is involved (the CA comes
from the `vault:certificates` relation and is injected via Heat at boot).

```bash
# 1. download the new FCOS image (check https://builds.coreos.fedoraproject.org/)
wget https://builds.coreos.fedoraproject.org/prod/streams/stable/builds/<38.build>/x86_64/fedora-coreos-<38.build>-openstack.x86_64.qcow2.xz
unxz -T0 fedora-coreos-<38.build>-openstack.x86_64.qcow2.xz

# 2. upload it to Glance
openstack image create fedora-coreos-<38.build> \
  --file fedora-coreos-<38.build>-openstack.x86_64.qcow2 \
  --disk-format qcow2 --container-format bare \
  --property os_distro=fedora-coreos

# 3. point the golden template at it (magnumclient uses JSON-patch ops)
openstack coe cluster template update k8s-ct-golden replace /image_id=<new-image-id>

# 4. verify
openstack coe cluster template show k8s-ct-golden -f value -c image_id
```

**What stays the same:** all cluster template labels, the flannel patch, the golden
template itself, the haproxy/keystone config. **What to verify after:** the new FCOS
works with k8s 1.26 (kernel/ignition compatibility), the pinned containerd 1.6.20
tarball still installs and runs, `heat-container-agent` boots;
create a test cluster before making it the default.

> Existing clusters keep their original image and continue running.

---

## 6. Lessons learned

1. **Bobcat magnum + k8s 1.26 does not work out of the box** — the Heat templates
   predate the 1.24 kubelet flag removal and don't configure CRI. `kube_tag`
   controls the k8s version but the templates assume pre-1.24 kubelet regardless.
2. **A missing `vault:certificates` relation silently breaks keystone TLS** — the
   charm installs no CA on the unit and `[drivers] openstack_ca_file` stays unset, so
   clusters boot with an empty `openstack_ca` and the in-guest agent fails TLS to
   keystone. Relate vault from the start; never hand-copy the CA or bake it into an
   image.
3. **`containerd` caches CNI config at startup** — changing `bin_dir` requires a full
   restart, not just file replacement.
4. **The standard CNI plugins tarball does NOT include `flannel`** — it's a separate
   binary shipped in `flannel-cni-plugin` images. The rancher-mirror init container
   copies `/flannel` and downloads the standard plugins in one step.
5. **Juju config changes re-render unit files** — always re-check `haproxy.cfg` and
   `magnum.conf` after `juju config` / `juju integrate` on the magnum app.
6. **Skyline nginx must be regenerated** after deploying any new service
   (catalog-based proxy routes are baked at charm render time).
7. **When patching minified JS, remove `.gz` companions** — nginx serves gzip
   versions when available, bypassing edits to the uncompressed `.js`.
8. **Skyline frontend silently swallows errors** — the generic "Unable to get Data"
   wraps any JS exception; check DevTools for the real TypeError.
9. **The driver's `containerd_version` default is too old for k8s ≥1.26** — k8s 1.26
   requires CRI v1 (containerd ≥1.6.x); always set it via template label.
10. **Upstream template defaults are intentional** — `container_runtime=host-docker`
    and the pre-1.6 containerd default target pre-1.24. For k8s ≥1.24 you MUST override
    via template labels.
11. **Flannel image `quay.io/coreos/flannel-cni:v0.3.0` is gone** — patch
    `flannel-service.sh` with the idempotent script (handles all states; survives
    reboots, reverted when the `python3-magnum` package is upgraded, not on a
    charm-only `juju refresh`).
12. **CSI image tags come from template labels** — the Cinder CSI plugin and its
    sidecars (`cinder_csi_plugin_tag`, `csi_attacher_tag`, `csi_provisioner_tag`, …)
    default to older releases. If CSI pods fail to pull or start on a newer k8s
    version, bump those labels in the cluster template and recreate the cluster; the
    `enable-cinder-csi.sh` fragment itself needs no patching.

**Permanent-fix recommendations (not done, noted for future work):**

* Upstream the flannel fragment fix to the **magnum** project so
  `install-cni-plugins` doesn't need re-patching after a package upgrade.
* Upstream the keystone `v2.0`-render fix (the int-vs-string template comparison)
  so the render patch doesn't need re-applying after `juju refresh`.
* Add a charm action (e.g. `apply-template-fixes`) that re-applies the flannel and
  keystone fixes after a refresh/package upgrade (proposed — no such action exists
  today).
