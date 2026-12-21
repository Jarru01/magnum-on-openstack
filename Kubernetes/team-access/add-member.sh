#!/usr/bin/env bash
# Give another team member access to a cluster you created (ServiceAccount model).
#
# Run it as the cluster creator with the admin kubeconfig selected (KUBECONFIG or
# --kubeconfig in the environment). It creates, idempotently:
#   namespace <name>, ServiceAccount <name>, RoleBinding <name>-<clusterrole>
#   and a long-lived token Secret <name>-token,
# and prints a kubeconfig for the member to stdout (progress goes to stderr).
#
# Usage:  add-member.sh <name> [clusterrole]        (default clusterrole: edit)
#         add-member.sh jano > jano-kubeconfig.yaml
#
# Revoke: kubectl -n <name> delete rolebinding <name>-<clusterrole>   (immediate)
# Remove: kubectl delete namespace <name>          (SA, token and workloads go too)
# After a CA rotation the token stays valid: run the script again and send the
# member the new kubeconfig (it carries the new cluster CA).
#
# Notes: the token has no expiry; it is valid until the ServiceAccount is deleted.
# ClusterRole "edit" lets the member read Secrets in their own namespace, so give
# each member their own namespace. Never bind "cluster-admin".
set -euo pipefail

NAME=${1:?usage: add-member.sh <name> [clusterrole]}
ROLE=${2:-edit}
if ! [[ $NAME =~ ^[a-z0-9]([-a-z0-9]{0,40}[a-z0-9])?$ ]]; then
  echo "invalid name '$NAME': use lowercase letters, digits and '-'" >&2
  exit 1
fi
if [ "$ROLE" = "cluster-admin" ]; then
  echo "refusing to bind cluster-admin" >&2
  exit 1
fi

kubectl apply -f - >&2 <<EOF
apiVersion: v1
kind: Namespace
metadata:
  name: ${NAME}
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ${NAME}
  namespace: ${NAME}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ${NAME}-${ROLE}
  namespace: ${NAME}
subjects:
- kind: ServiceAccount
  name: ${NAME}
  namespace: ${NAME}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: ${ROLE}
---
apiVersion: v1
kind: Secret
metadata:
  name: ${NAME}-token
  namespace: ${NAME}
  annotations:
    kubernetes.io/service-account.name: ${NAME}
type: kubernetes.io/service-account-token
EOF

# The token controller fills the Secret asynchronously.
TOKEN=""
for _ in $(seq 1 30); do
  TOKEN=$(kubectl -n "$NAME" get secret "${NAME}-token" -o jsonpath='{.data.token}' 2>/dev/null | base64 -d || true)
  [ -n "$TOKEN" ] && break
  sleep 1
done
if [ -z "$TOKEN" ]; then
  echo "token for ${NAME} was not issued" >&2
  exit 1
fi

SERVER=$(kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.server}')
CA=$(kubectl config view --minify --raw -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')
CLUSTER=$(kubectl config view --minify -o jsonpath='{.clusters[0].name}')
if [ -z "$CA" ]; then
  echo "the current kubeconfig has no embedded CA (certificate-authority-data)" >&2
  exit 1
fi

cat <<EOF
apiVersion: v1
kind: Config
clusters:
- name: ${CLUSTER}
  cluster:
    server: ${SERVER}
    certificate-authority-data: ${CA}
users:
- name: ${NAME}
  user:
    token: ${TOKEN}
contexts:
- name: ${NAME}@${CLUSTER}
  context:
    cluster: ${CLUSTER}
    user: ${NAME}
    namespace: ${NAME}
current-context: ${NAME}@${CLUSTER}
EOF
echo "kubeconfig for ${NAME} written to stdout (namespace ${NAME}, role ${ROLE})" >&2
