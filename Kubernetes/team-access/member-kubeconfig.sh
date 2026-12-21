#!/usr/bin/env bash
# Print a kubeconfig for a team member whose namespace, ServiceAccount and token
# Secret already exist (created by add-member.sh or by the team-access Helm chart).
#
# Run it as the cluster creator with the admin kubeconfig selected (KUBECONFIG).
# Usage:  member-kubeconfig.sh <name> > <name>-kubeconfig.yaml
#
# The kubeconfig carries the server address, the cluster CA and the member's
# ServiceAccount token; the member's default namespace is <name>. After a CA
# rotation the token stays valid: run this again to embed the new CA.
set -euo pipefail

NAME=${1:?usage: member-kubeconfig.sh <name>}

# The token controller fills the Secret asynchronously.
TOKEN=""
for _ in $(seq 1 30); do
  TOKEN=$(kubectl -n "$NAME" get secret "${NAME}-token" -o jsonpath='{.data.token}' 2>/dev/null | base64 -d || true)
  [ -n "$TOKEN" ] && break
  sleep 1
done
if [ -z "$TOKEN" ]; then
  echo "no token in secret ${NAME}/${NAME}-token (is ${NAME} a member?)" >&2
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
echo "kubeconfig for ${NAME} written to stdout" >&2
