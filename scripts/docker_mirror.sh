#!/bin/bash
#
# ceph-build library script: pull docker.io images through the lab's
# pull-through cache instead of logging in to Docker Hub.

# docker_mirror_setup - Point this shell's podman (and anything it starts)
#   at a registries.conf that lists the lab's quay-int proxy cache as a
#   mirror of docker.io.  Jobs that run untrusted code use this instead of
#   a Docker Hub login: the login leaves the token in the environment and
#   in ~/.config/containers/auth.json, and the anonymous pull limit is per
#   source address, which the lab's builders share.
#
#   podman tries the mirror first and falls back to docker.io, so an image
#   the cache refuses (it only serves anonymous pulls of repositories it
#   already holds) still pulls, anonymously.
#
#   Does nothing (leaving podman on its defaults) off-lab (the probe
#   fails), without podman, or when the host's registries.conf has tables
#   of its own: the stock file is top-level keys only, and appending to
#   anything else could produce a file podman rejects.
# Arguments: (none)
# Variables:
#   WORKSPACE - Directory the generated registries.conf is written to.
#   CEPH_DOCKER_MIRROR - host/organization of the cache; set it empty to
#                        disable.
docker_mirror_setup() {
    local mirror="${CEPH_DOCKER_MIRROR-quay-int.front.sepia.ceph.com/mirror-docker}"
    [ "${mirror}" ] || return 0
    command -v podman > /dev/null || return 0
    local system_conf=/etc/containers/registries.conf
    if grep -qs '^[[:space:]]*\[' "${system_conf}"; then
        echo "docker_mirror_setup: ${system_conf} has tables of its own; not adding the mirror" >&2
        return 0
    fi
    # an unauthenticated /v2/ answers 401 when the registry is up
    local code
    code=$(curl -s --max-time 5 -o /dev/null -w '%{http_code}' "https://${mirror%%/*}/v2/") || return 0
    [ "${code}" = 200 ] || [ "${code}" = 401 ] || return 0
    local conf="${WORKSPACE:-${PWD}}/registries.conf"
    {
        # keep the host's own top-level settings ahead of the tables
        cat "${system_conf}" 2> /dev/null || true
        cat << EOF_CONF

[[registry]]
prefix = "docker.io"
location = "docker.io"

[[registry.mirror]]
location = "${mirror}"
EOF_CONF
    } > "${conf}"
    export CONTAINERS_REGISTRIES_CONF="${conf}"
}

# vim: ts=4 sw=4 expandtab
