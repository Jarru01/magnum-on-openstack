#!/usr/bin/env python3
"""Repair the two Bobcat-era magnum fragments that break Flannel clusters.

1. flannel-service.sh (cluster creation)
2. rotate-kubernetes-ca-certs-master.sh (``openstack coe ca rotate``)

Both are idempotent and can be applied in one run (the default).

--- 1. flannel-service.sh -------------------------------------------------

The Bobcat-era template fragment renders an ``install-cni-plugins`` init
container that pulls a retired image (``${_prefix}flannel-cni:${FLANNEL_CNI_TAG}``
-> ``quay.io/coreos/flannel-cni:v0.3.0``, now gone).  This script moves that
init container to the known-good state:

    image: docker.io/rancher/mirrored-flannelcni-flannel-cni-plugin:v1.1.2
    args : cp /flannel -> /opt/cni/bin/flannel
           + download standard CNI plugins

Recognised states (classified from the current init container block):

  * PRISTINE       ${_prefix}flannel-cni:${FLANNEL_CNI_TAG} + magnum-install-cni.sh
  * BUSYBOX        busybox:1.36 + inline wget (plugins only, no flannel binary)
  * RANCHER_OLDARG rancher mirror image + magnum-install-cni.sh
  * FINAL          rancher mirror image + cp /flannel + wget  -> no-op

--- 2. rotate-kubernetes-ca-certs-master.sh -------------------------------

The CA-rotation script ends with an unconditional
``kubectl patch daemonset -n kube-system calico-node`` under
``set -eu -o pipefail``.  With Flannel there is no calico-node DaemonSet, so
the script exits 1 after the master certificates were already replaced; the
worker part never runs, the worker keeps the old CA and goes NotReady.  The
fix runs the patch only when the DaemonSet exists.

Recognised states:

  * PRISTINE       unconditional calico-node patch
  * FINAL          patch guarded by ``kubectl get daemonset ... calico-node``
                   -> no-op

Note: run the rotation as the cluster creator.  With Heat's
``deferred_auth_method = trusts`` a stack update by another user regenerates
the stack trust and the nodes' completion signals then fail in Heat
("Attempt to use stored_context with no user_creds"), so the update hangs
until the stack timeout even with this fix.

Safety (both fragments):

  * writes only when the content is one of the known pre-states;
  * refuses (exit 2) and prints the relevant part when it cannot classify it;
  * backs the file up (``<file>.bak.<timestamp>``) before writing;
  * validates after writing (bash syntax, final markers, structure intact)
    and restores the backup if anything fails (exit 1).

Usage:

    python3 fix-flannel-final.py [--path PATH] [--rotate-path PATH]
                                 [--only flannel|rotate] [--dry-run]
                                 [--no-backup]

Exit code: 0 = both fragments in the final state, 1 = a write was rolled
back, 2 = a fragment was missing or unrecognised (nothing written to it).
"""

import argparse
import difflib
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_PATH = (
    "/usr/lib/python3/dist-packages/magnum/drivers/common/templates/"
    "kubernetes/fragments/flannel-service.sh"
)

FINAL_BLOCK = """      - name: install-cni-plugins
        image: docker.io/rancher/mirrored-flannelcni-flannel-cni-plugin:v1.1.2
        command:
        - sh
        args:
        - -c
        - "cp /flannel /host/opt/cni/bin/flannel && chmod 755 /host/opt/cni/bin/flannel && cd /host/opt/cni/bin/ && wget -qO- https://github.com/containernetworking/plugins/releases/download/v1.3.0/cni-plugins-linux-amd64-v1.3.0.tgz | tar xz && ls"
        volumeMounts:
        - name: host-cni-bin
          mountPath: /host/opt/cni/bin/
        - name: flannel-cfg
          mountPath: /etc/kube-flannel/
"""

OLD_CNI_SCRIPT = """  magnum-install-cni.sh: |
    #!/bin/sh
    set -e -x;
    if [ -w "/host/opt/cni/bin/" ]; then
      cp /opt/cni/bin/* /host/opt/cni/bin/;
      echo "Wrote CNI binaries to /host/opt/cni/bin/";
    fi;
"""

BLOCK_RE = re.compile(
    r"(?ms)^      - name: install-cni-plugins\n.*?(?=^      - name: install-cni\n)"
)

FINAL_MARKER = "cp /flannel /host/opt/cni/bin/flannel"

ROTATE_DEFAULT_PATH = (
    "/usr/lib/python3/dist-packages/magnum/drivers/common/templates/"
    "kubernetes/fragments/rotate-kubernetes-ca-certs-master.sh"
)

_CALICO_PATCH = (
    "kubectl patch daemonset -n kube-system calico-node -p "
    "'{\"spec\":{\"template\":{\"metadata\":{\"annotations\":"
    "{\"ca-rotation\": \"2\"}}}}}';"
)


ROTATE_FINAL = (
    "    # KIS fix: calico-node exists only with the Calico network driver"
    " (Flannel has none)\n"
    "    if kubectl get daemonset -n kube-system calico-node >/dev/null 2>&1;"
    " then\n"
    "        " + _CALICO_PATCH + "\n"
    "    fi\n"
)

ROTATE_GUARD = "if kubectl get daemonset -n kube-system calico-node"
# the unguarded patch at exactly 4 spaces of indentation (inside the guard it has 8)
ROTATE_PRISTINE_RE = re.compile(r"(?m)^ {4}" + re.escape(_CALICO_PATCH) + r"\n")
ROTATE_END = 'echo "END: rotate CA certs on master"'


def classify(block: str) -> str:
    if FINAL_MARKER in block:
        return "FINAL"
    if "busybox" in block:
        return "BUSYBOX"
    if "flannel-cni" in block and "FLANNEL_CNI_TAG" in block:
        return "PRISTINE"
    if "rancher" in block and "magnum-install-cni.sh" in block:
        return "RANCHER_OLDARG"
    return "UNKNOWN"


def _read(path: Path) -> str:
    # bytes in/out: keep the fragment's LF line endings on every platform
    return path.read_bytes().decode("utf-8")


def _write(path: Path, content: str) -> None:
    path.write_bytes(content.encode("utf-8"))


def bash_syntax_ok(path: Path):
    """Return (checked, ok). Skipped (checked=False) when bash is unavailable."""
    if sys.platform == "win32":
        return False, True
    bash = shutil.which("bash")
    if not bash:
        return False, True
    result = subprocess.run(
        [bash, "-n", str(path)], capture_output=True, text=True
    )
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
    return True, result.returncode == 0


def _write_validated(path: Path, original: str, new_content: str,
                     no_backup: bool, checks) -> int:
    """Back up, write, run ``checks(reread)`` and roll back on any problem."""
    backup = None
    if not no_backup:
        backup = path.with_name(
            path.name + ".bak." + datetime.now().strftime("%Y%m%d-%H%M%S")
        )
        shutil.copy2(path, backup)

    _write(path, new_content)

    reread = _read(path)
    problems = list(checks(reread))
    checked, ok = bash_syntax_ok(path)
    if checked and not ok:
        problems.append("bash syntax check failed")
    if not checked:
        print("WARN   : bash not available; skipped syntax check")

    if problems:
        for problem in problems:
            print(f"ERROR  : {problem}")
        if backup:
            shutil.copy2(backup, path)
            print(f"Restored backup: {backup}")
        else:
            _write(path, original)
            print("Restored original content (backup disabled)")
        return 1

    if backup:
        print(f"Backup : {backup}")
    return 0


def _show_diff(path: Path, original: str, new_content: str) -> None:
    diff = difflib.unified_diff(
        original.splitlines(keepends=True),
        new_content.splitlines(keepends=True),
        fromfile=str(path),
        tofile=str(path) + " (patched)",
    )
    sys.stdout.writelines(diff)


def patch_flannel(path: Path, dry_run: bool, no_backup: bool) -> int:
    print("== flannel-service.sh")
    if not path.is_file():
        print(f"ERROR: fragment not found: {path}")
        return 2

    original = _read(path)
    match = BLOCK_RE.search(original)
    if not match:
        print(
            "ERROR: could not locate the install-cni-plugins init container "
            "block; refusing to write."
        )
        return 2

    state = classify(match.group(0))
    print(f"Target : {path}")
    print(f"State  : {state}")

    if state == "FINAL":
        print("Already in the final state - nothing to do (no-op).")
        return 0

    if state == "UNKNOWN":
        print("ERROR: unrecognised init container content; refusing to write.")
        print("--- current block ---")
        print(match.group(0), end="")
        print("---------------------")
        return 2

    new_content = original[: match.start()] + FINAL_BLOCK + original[match.end() :]

    removed_cni_script = False
    if OLD_CNI_SCRIPT in new_content:
        new_content = new_content.replace(OLD_CNI_SCRIPT, "", 1)
        removed_cni_script = True

    if new_content == original:
        print("No content change produced - nothing to do (no-op).")
        return 0

    note = (" (removed unused magnum-install-cni.sh ConfigMap entry)"
            if removed_cni_script else "")
    if dry_run:
        print(f"Would patch {state} -> FINAL{note}")
        _show_diff(path, original, new_content)
        return 0

    def checks(reread):
        new_match = BLOCK_RE.search(reread)
        if not new_match:
            yield "init container block not found after write"
        elif classify(new_match.group(0)) != "FINAL":
            yield "block is not in the final state after write"
        if FINAL_MARKER not in reread:
            yield "final marker missing after write"
        if reread.count("kind: DaemonSet") != original.count("kind: DaemonSet"):
            yield "kind: DaemonSet count changed"

    rc = _write_validated(path, original, new_content, no_backup, checks)
    if rc == 0:
        print(f"Patched: {state} -> FINAL{note}")
        print("OK")
    return rc


def classify_rotate(content: str) -> str:
    unguarded = len(ROTATE_PRISTINE_RE.findall(content))
    if ROTATE_GUARD in content and unguarded == 0:
        return "FINAL"
    if unguarded == 1 and ROTATE_GUARD not in content:
        return "PRISTINE"
    return "UNKNOWN"


def patch_rotate(path: Path, dry_run: bool, no_backup: bool) -> int:
    print("== rotate-kubernetes-ca-certs-master.sh")
    if not path.is_file():
        print(f"ERROR: fragment not found: {path}")
        return 2

    original = _read(path)
    state = classify_rotate(original)
    print(f"Target : {path}")
    print(f"State  : {state}")

    if state == "FINAL":
        print("Already in the final state - nothing to do (no-op).")
        return 0

    if state == "UNKNOWN":
        print("ERROR: unrecognised calico-node handling; refusing to write.")
        for line in original.splitlines():
            if "calico" in line:
                print(f"  | {line}")
        return 2

    new_content = ROTATE_PRISTINE_RE.sub(lambda _m: ROTATE_FINAL, original, count=1)

    if dry_run:
        print("Would patch PRISTINE -> FINAL (guard the calico-node patch)")
        _show_diff(path, original, new_content)
        return 0

    def checks(reread):
        if classify_rotate(reread) != "FINAL":
            yield "fragment is not in the final state after write"
        if ROTATE_END not in reread:
            yield "END marker missing after write"
        if reread.count("\n") != original.count("\n") + 3:
            yield "unexpected line count after write"

    rc = _write_validated(path, original, new_content, no_backup, checks)
    if rc == 0:
        print("Patched: PRISTINE -> FINAL")
        print("OK")
    return rc


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--path", default=DEFAULT_PATH,
                        help="flannel-service.sh fragment to patch")
    parser.add_argument("--rotate-path", default=ROTATE_DEFAULT_PATH,
                        help="rotate-kubernetes-ca-certs-master.sh fragment")
    parser.add_argument("--only", choices=("flannel", "rotate"),
                        help="patch only one of the two fragments")
    parser.add_argument("--dry-run", action="store_true", help="show diff only")
    parser.add_argument("--no-backup", action="store_true", help="skip backup")
    args = parser.parse_args()

    results = []
    if args.only in (None, "flannel"):
        results.append(patch_flannel(Path(args.path), args.dry_run,
                                     args.no_backup))
    if args.only in (None, "rotate"):
        if results:
            print()
        results.append(patch_rotate(Path(args.rotate_path), args.dry_run,
                                    args.no_backup))
    return max(results)


if __name__ == "__main__":
    sys.exit(main())