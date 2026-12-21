# Magnum Cluster Guides on OpenStack (MAAS + Juju)

Guides, configuration files and notes on deploying the OpenStack **Magnum**
service on a private OpenStack cloud managed with **MAAS** and **Juju**, up to
creating working Kubernetes clusters.

Stack: OpenStack 2023.2 (Bobcat), Magnum 17.0.1 with the Heat driver
`k8s_fedora_coreos_v1`, Kubernetes 1.26 on Fedora CoreOS 38, Skyline, Juju
charms on MAAS. Built on a 2-node lab cloud; Cinder CSI storage was verified on
a second cloud that has Cinder. The cluster template in these guides includes
all the fixes below, so creating a cluster needs no SSH or manual work on the
nodes.

> **Placeholders and lab topology:** IPs use the RFC 5737 documentation ranges,
> and values to replace (external network, DNS resolver, keypair, image, flavor)
> are written in `<angle brackets>`. The cluster template guide has a table of
> them. The lab cloud's floating IPs are not routable from outside, so some
> guides include MAAS `nft` DNAT workarounds that a cloud with routable
> floating IPs does not need.

## Start here: getting Magnum working

Read these four in order. They take you from a deployed cloud to a working cluster:

1. [Magnum deployment guide](Magnum/magnum-deployment-guide.md): deploy the service
   (including the `vault:certificates` relation), the post-deploy fixes, and the
   trustee domain setup.
2. [Magnum fixes & maintenance](OpenStack/magnum-fixes-and-maintenance.md) §1–3: the
   recurring unit-level fixes to keep in place (keystone v3, the flannel fragment
   patch and the `policy.d` overrides).
3. [Golden cluster template](Magnum/golden-cluster-template.md): create the
   cloud-wide template and onboard a project/user.
4. [Cluster usage (kubectl)](Kubernetes/k8s-cluster-usage.md): download the
   kubeconfig and use the cluster.

Optional next steps: [Kubernetes dashboard](Kubernetes/kubernetes-dashboard.md) ·
[Cloud prerequisites](OpenStack/cloud-prerequisites.md) ·
[Known limitations](OpenStack/limitations.md).

## Reference (all documents)

Document | Description
--- | ---
[Magnum deployment guide](Magnum/magnum-deployment-guide.md) | Deploying the magnum service + trustee domain setup, charm quirks, project-layout gotchas
[Golden cluster template](Magnum/golden-cluster-template.md) | The canonical template, onboarding a new project/user, the kubeconfig permission model and create/delete failure modes
[First cluster build log](Magnum/first-cluster-build-log.md) | How the first working cluster was built (the five defects behind the golden template)
[Cluster usage (kubectl)](Kubernetes/k8s-cluster-usage.md) | Getting the kubeconfig (CLI & Skyline), installing kubectl, reachability workarounds (lab topology), production access model
[Kubernetes dashboard](Kubernetes/kubernetes-dashboard.md) | Logging in (token / skip) and exposing the dashboard (Octavia LB / proxy / NodePort+DNAT)
[Magnum fixes & maintenance](OpenStack/magnum-fixes-and-maintenance.md) | Recurring charm quirks, the flannel fix, Skyline Container Infra fixes, FCOS upgrades, lessons learned
[Disaster recovery](OpenStack/disaster-recovery.md) | Power outage / full reboot procedure, etcd durability notes
[Architecture overview](OpenStack/architecture-overview.md) | How Magnum → Heat creates clusters, component maps, storage model
[Cloud prerequisites](OpenStack/cloud-prerequisites.md) | What a target cloud must provide (API reachability, egress, Cinder/Octavia/Barbican) + symptom table
[Known limitations](OpenStack/limitations.md) | Internet dependency, EOL stack, storage/PVCs by cloud, etcd backups, LoadBalancer verified, no PodSecurity admission or audit log
[Flannel patch](Magnum/fix-flannel-final.py) | Patches two magnum fragments idempotently: `flannel-service.sh` (init container copies `/flannel` from the rancher mirror and fetches the standard CNI plugins, eliminating node-level CNI fixes) and `rotate-kubernetes-ca-certs-master.sh` (CA rotation no longer fails on the missing `calico-node` DaemonSet)
[Team access script](Kubernetes/team-access/add-member.sh) | Lets the cluster creator give another team member access: own namespace, ServiceAccount, RoleBinding (`edit`) and a token kubeconfig printed to stdout ([`member-kubeconfig.sh`](Kubernetes/team-access/member-kubeconfig.sh) prints the kubeconfig again, e.g. after a CA rotation)
[Team access Helm chart](Kubernetes/helm/team-access) | The same for a whole team from a list of members, with a ResourceQuota and LimitRange per member namespace
[Keystone kubeconfig script](Kubernetes/keystone-access/keystone-kubeconfig.sh) | Builds a secret-free kubeconfig that authenticates with the user's Keystone application credential via `client-keystone-auth` (k8s-keystone-auth webhook, roles `k8s_admin` / `k8s_developer` / `k8s_viewer`)
[Demo app Helm chart](Kubernetes/helm/demo-web) | Minimal example application (nginx + ConfigMap page, ClusterIP / NodePort / LoadBalancer) for trying Helm on a cluster
[Magnum policy overrides](Magnum/policy.d/90-kis-restrict.yaml) | `/etc/magnum/policy.d` file: only the cluster creator (or admin) deletes a cluster or rotates its CA; only the owning project (or admin) edits or deletes a cluster template (see the fixes doc §1, issue 6)
[Kubeconfig examples](Kubernetes/kubeconfig-dashboard-token.example.yaml) / [DNAT](Kubernetes/kubeconfig-dnat.example.yaml) | Ready templates for dashboard and DNAT kubeconfig files

## Troubleshooting

### Issue 1: Kubeconfig download fails with 403

`openstack coe cluster config` / Skyline **Download kubeconfig** → 403 *"Policy
doesn't allow certificate:get to be performed"*. Only the cluster creator (or a
cloud administrator) passes Magnum's certificates policy: the client generates a
`CN=admin, O=system:masters` key + CSR (= cluster-admin) and Magnum signs it via
`certificate:create`, so Magnum gates both calls.

#### Solution

The model is **one cluster per owner**: let the user create their own cluster
(self-service) and download its kubeconfig themselves. Do **not** grant the `admin`
role for kubeconfig access: in Magnum `admin` is not project-scoped (an `admin` in
any project can view, resize and delete clusters in **all** projects), so keep it
for cloud administrators. Full permission model + options:
[`Magnum/golden-cluster-template.md`](Magnum/golden-cluster-template.md). To let
other team members use a cluster, the creator gives them ServiceAccount access:
[`Kubernetes/k8s-cluster-usage.md`](Kubernetes/k8s-cluster-usage.md) ("Giving team
members access").

### Issue 2: Cluster delete fails for a `member` user

Delete → *"Failed to pre-delete resources for cluster … Policy does not allow this
request to be performed. (HTTP 403)"*. Only on clouds with **Octavia** in the
Keystone catalog: teardown then lists the cluster's Octavia load balancers with the
user's token, which requires `load-balancer_member` **and** `member`. Without
Octavia this step is skipped and `member` alone is enough.

#### Solution

On clouds with Octavia:

```bash
openstack role add --project <project> --user <user> load-balancer_member
```

A cluster that already failed stays at `DELETE_FAILED` until deleted by a principal
with the role (see [`Magnum/golden-cluster-template.md`](Magnum/golden-cluster-template.md):
permission + failure modes).

### Issue 3: Cluster create fails mid-deploy (deploy timeout)

`CREATE_FAILED` with `status_reason: deploy_status_code : Deployment exited with
non-zero status code: 1`, and the deployment logs show the kube-apiserver
`resource quota evaluation timed out`. The master is under-resourced (e.g. a
`1c1r10d` flavor).

#### Solution

Use flavor **≥ `2c2r20d`** (golden template default). See
[`Magnum/golden-cluster-template.md`](Magnum/golden-cluster-template.md).

### Issue 4: Skyline "Error, Unable to get Data" on Create Cluster

Upstream JS bug in `checkVolumeQuota()`: it destructures `cinderQuota` without a
fallback when Cinder is absent.

#### Solution

Patch `{left:l=0}=r` → `{left:l=0}=r||{}` in the minified console JS on each Skyline
unit, and run `regenerate-nginx` on **every** Skyline unit (the nginx config is
per-unit, so running it on the leader only leaves the other units stale) if Container
Infra tabs were rendered before magnum existed.
[`Magnum/first-cluster-build-log.md`](Magnum/first-cluster-build-log.md).

### Issue 5: `openstack coe ...` empty reply / Skyline 502

Every other API works, only magnum fails. The charm's keystone template has an
int-vs-string bug: keystone publishes `api_version` as an int, the interface
JSON-decodes it to int `3`, but the template compares to string `"3"`, so renders
emit the legacy `v2.0` auth paths, which breaks auth.

#### Solution

Patch the render template once so all future renders emit `v3` (and correct the
already-rendered file if needed):
[`OpenStack/magnum-fixes-and-maintenance.md`](OpenStack/magnum-fixes-and-maintenance.md) §1.

### Issue 6: Cluster build stalls because nodes can't reach the OpenStack APIs

Cluster sits at `master_config_deployment`; on the master,
`sudo podman logs heat-container-agent` shows
`Error communicating with http://<heat>:<port>/...` and `Source [heat]
Unavailable`. The public Keystone/Heat endpoints are not reachable from the tenant
network: the agent authenticates to Keystone with a baked `auth_url` and resolves
Heat through the catalog `publicURL`.

#### Solution

Route/firewall the **public** Keystone and Heat API addresses (Keystone 5000; Heat
**8000 and 8004**) to the cluster networks, then let the agent retry (or restart it:
`sudo systemctl restart heat-container-agent`). Verify with `curl` from the master,
**not** `ping` (ICMP is commonly dropped while the TCP API ports work). Full
checklist: [`OpenStack/cloud-prerequisites.md`](OpenStack/cloud-prerequisites.md).

### Issue 7: Node can't pull the agent image (no egress)

`heat-container-agent.service` is `failed` and no container exists;
`journalctl -u heat-container-agent` shows
`pinging container registry registry-1.docker.io: i/o timeout`. New nodes need
internet egress for the agent image, k8s binaries, CNI and CSI images. The unit has
no `Restart=`, so it stays failed even after egress returns.

#### Solution

Restore egress (or build the cluster on a network that has it), then restart the
unit on the node: `sudo systemctl restart heat-container-agent`. If the cluster
already timed out, delete and recreate it.

## About

Companion repository to a diploma thesis on Kubernetes-as-a-Service with OpenStack
Magnum. The custom Skyline charm used here lives in
[Jarru01/skyline-charm](https://github.com/Jarru01/skyline-charm).
