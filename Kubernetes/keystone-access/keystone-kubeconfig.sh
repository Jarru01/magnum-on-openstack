#!/usr/bin/env bash
# Print a Keystone-token kubeconfig for a Magnum cluster (no secrets inside).
#
# kubectl runs client-keystone-auth for every request; it gets a fresh Keystone
# token from the user's application credential, and the cluster's
# k8s-keystone-auth webhook maps the user's k8s_admin / k8s_developer /
# k8s_viewer role in the cluster's project to Kubernetes permissions.
#
# Run with the OpenStack CLI environment of a user who can read the cluster CA
# (certificate:get: the cluster creator, or any project member if the optional
# policy.d rule from k8s-cluster-usage.md is installed):
#   keystone-kubeconfig.sh <cluster> [cloud-ca-file] > <cluster>-keystone.yaml
# The kubeconfig can be shared with the whole team. Each user then sets:
#   export OS_AUTH_URL=<keystone v3 URL>
#   export OS_APPLICATION_CREDENTIAL_ID=<id> OS_APPLICATION_CREDENTIAL_SECRET=<secret>
# and needs client-keystone-auth on the PATH.
set -euo pipefail

CLUSTER=${1:?usage: keystone-kubeconfig.sh <cluster> [cloud-ca-file]}
CLOUD_CA=${2:-${OS_CACERT:-}}
KEYSTONE_URL=${OS_AUTH_URL:?OS_AUTH_URL is not set (source your openrc first)}

API=$(openstack coe cluster show "$CLUSTER" -f value -c api_address)
CA=$(openstack coe ca show "$CLUSTER" | base64 -w0)
if [ -z "$API" ] || [ -z "$CA" ]; then
  echo "could not read api_address or CA of cluster $CLUSTER" >&2
  exit 1
fi

cat <<EOF
apiVersion: v1
kind: Config
clusters:
- name: ${CLUSTER}
  cluster:
    server: ${API}
    certificate-authority-data: ${CA}
users:
- name: keystone
  user:
    exec:
      apiVersion: client.authentication.k8s.io/v1beta1
      command: client-keystone-auth
      args:
      - --keystone-url=${KEYSTONE_URL}
EOF
if [ -n "$CLOUD_CA" ]; then
  echo "      - --cacert=${CLOUD_CA}"
fi
cat <<EOF
contexts:
- name: ${CLUSTER}-keystone
  context:
    cluster: ${CLUSTER}
    user: keystone
current-context: ${CLUSTER}-keystone
EOF
echo "kubeconfig for $CLUSTER written to stdout (no secrets inside)" >&2
