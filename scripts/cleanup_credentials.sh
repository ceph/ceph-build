#!/bin/bash
# Remove the credential files ceph-build jobs leave on a builder.
#
# Run as the last post-build step of any job that writes one of them
# (freestyle: an always-run postbuildscript; pipeline: post { always }).
# Every job writes what it needs at the start of its own build.
#
# The files are shared by every build on the node, so this must not run
# while another build is using them: it refuses on a node with more than
# one executor.

executors=$(curl -fsS --max-time 20 \
    "${JENKINS_URL%/}/computer/${NODE_NAME}/api/json?tree=numExecutors" |
    jq -r '.numExecutors // empty' 2>/dev/null)
if [ "${EXECUTOR_NUMBER:-0}" != 0 ] || [ "${executors:-1}" != 1 ]; then
    echo "ERROR: cleanup_credentials: ${NODE_NAME} has more than one executor;" \
         "not removing credentials another build may be using" >&2
    exit 1
fi
if [ -z "$executors" ]; then
    echo "WARNING: cleanup_credentials: could not read the executor count of ${NODE_NAME}" >&2
fi

uid=$(id -u)

# default auth file, wherever podman put it (/run/user/<uid> or /tmp)
if command -v podman >/dev/null; then
    env -u REGISTRY_AUTH_FILE podman logout --all || true
fi

# chacra API key, IBM COS sccache keys, pulp-cli password
rm -f "$HOME/.chacractl" \
      "$HOME/.aws/credentials" \
      "$HOME/.config/pulp/cli.toml" || true

# registry logins (podman, skopeo)
rm -f ${REGISTRY_AUTH_FILE:+"$REGISTRY_AUTH_FILE"} \
      "$HOME/.config/containers/auth.json" \
      "$HOME/manifest.auth.json" \
      "${XDG_RUNTIME_DIR:-/run/user/$uid}/containers/auth.json" \
      "/run/containers/$uid/auth.json" || true

# setup_sccache.sh exports the sccache bucket keys from pbuilderrc
sed -i '/AWS_ACCESS_KEY_ID\|AWS_SECRET_ACCESS_KEY/d' "$HOME/.pbuilderrc" 2>/dev/null || true

# root's copies: "sudo podman login" and the pbuilderrc copied to /root
if sudo -n true 2>/dev/null; then
    if command -v podman >/dev/null; then
        sudo -n env -u REGISTRY_AUTH_FILE podman logout --all || true
    fi
    sudo -n rm -f /run/containers/0/auth.json \
                  /run/user/0/containers/auth.json \
                  /root/.config/containers/auth.json || true
    sudo -n sed -i '/AWS_ACCESS_KEY_ID\|AWS_SECRET_ACCESS_KEY/d' /root/.pbuilderrc 2>/dev/null || true
fi

echo "cleanup_credentials: removed credential files from $(hostname)"
