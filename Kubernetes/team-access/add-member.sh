#!/usr/bin/env bash
# Give another team member access to a cluster you created (ServiceAccount model).
#
# Run it as the cluster creator with the admin kubeconfig selected (KUBECONFIG or
# --kubeconfig in the environment). It creates, idempotently:
#   namespace <name>, ServiceAccount <name>, RoleBinding <name>-<clusterrole>
#   and a long-lived token Secret <name>-token,
# and prints a kubeconfig for the member to stdout (progress goes to stderr).
# For a whole team with resource quotas, use the Helm chart in ../helm/team-access.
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
# Isolation is for trusted teams only: Magnum heat-driver clusters lack the
# PodSecurity admission plugin, so a member with "edit" can run a privileged pod
# (even on the master) and reach cluster-admin.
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

exec "$(dirname "$0")/member-kubeconfig.sh" "$NAME"
