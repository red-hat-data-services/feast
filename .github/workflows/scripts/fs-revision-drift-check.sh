#!/usr/bin/env bash
# Non-blocking Feature Store revision drift check (RHAI-57591 / RHAI-139123).
#
# For each feast release branch, compares:
#   1. the revision the deployed operator image was built from
#      (OCI git.commit label via skopeo when Quay auth works, otherwise the
#       last operator-affecting commit on the branch as a proxy for the
#       floating tag), against
#   2. the vendored manifests revision in feast-module-operator
#      (.manifest-source-commit, falling back to the COMMIT_SHA pinned in
#       hack/scripts/get-manifests.sh).
#
# Never fails the workflow: on drift sets outputs.drift=true and emits a
# markdown report consumed by the notify step.
set -uo pipefail

log() { echo "[fs-revision-drift] $*"; }

# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

# Image revision: OCI git.commit label when Quay auth allows skopeo inspect,
# otherwise the branch proxy commit. Sets IMAGE_COMMIT/IMAGE_SOURCE/IMAGE_URL
# as globals (must NOT run inside a command substitution).
image_revision() {
    local branch="$1" image_tag="rhoai-${1#rhoai-}"
    local image="${IMAGE_REPO}:${image_tag}"
    local inspect_json=""

    if [ -n "${QUAY_USERNAME:-}" ] && [ -n "${QUAY_TOKEN:-}" ]; then
        inspect_json=$(skopeo inspect --creds "${QUAY_USERNAME}:${QUAY_TOKEN}" \
            "docker://${image}" 2>/dev/null) || inspect_json=""
    fi
    if [ -z "$inspect_json" ]; then
        # Retry anonymously in case the repository is public.
        inspect_json=$(skopeo inspect "docker://${image}" 2>/dev/null) || inspect_json=""
    fi

    if [ -n "$inspect_json" ]; then
        local commit url digest
        commit=$(jq -r '.Labels["git.commit"] // empty' <<<"$inspect_json")
        url=$(jq -r '.Labels["git.url"] // empty' <<<"$inspect_json")
        digest=$(jq -r '.Digest // empty' <<<"$inspect_json")
        if [ -n "$commit" ]; then
            IMAGE_SOURCE="skopeo ${image} (${digest:-unknown digest})"
            IMAGE_URL="$url"
            IMAGE_COMMIT="$commit"
            return 0
        fi
        log "WARNING: ${image} inspectable but missing git.commit label; using branch proxy"
    else
        log "WARNING: could not inspect ${image} (no/failed Quay auth); using branch proxy commit"
    fi

    IMAGE_SOURCE="git proxy: last operator-affecting commit on ${branch} (Quay inspect unavailable)"
    IMAGE_URL="https://github.com/red-hat-data-services/feast"
    operator_proxy_commit "$branch" || return 1
    IMAGE_COMMIT="$operator_proxy_commit_result"
    [ -n "$IMAGE_COMMIT" ]
}

# Last commit on the given branch that affects the operator Konflux component.
# Mirrors the CEL path filter in .tekton/odh-feast-operator-*-push.yaml.
# Sets operator_proxy_commit_result.
operator_proxy_commit() {
    local branch="$1"
    git fetch --quiet origin "${branch}" --filter=blob:none
    operator_proxy_commit_result=$(git log -1 --format=%H "FETCH_HEAD" -- \
        infra/feast-operator \
        '.tekton/odh-feast-operator*' \
        Dockerfiles/Dockerfile.feast-operator.konflux)
    [ -n "$operator_proxy_commit_result" ]
}

# Vendored manifests revision in feast-module-operator for the matching branch.
# Sets VENDORED_COMMIT/VENDORED_SOURCE as globals.
vendored_revision() {
    local branch="$1"
    local raw_base="https://raw.githubusercontent.com/${MODULE_OPERATOR_REPO}/${branch}"

    local marker
    marker=$(curl -fsSL "${raw_base}/config/manifests/feastoperator/.manifest-source-commit" 2>/dev/null | tr -d '[:space:]') || true
    if [ -n "$marker" ]; then
        VENDORED_SOURCE="feast-module-operator@${branch} .manifest-source-commit"
        VENDORED_COMMIT="$marker"
        return 0
    fi

    # Older releases ship without the provenance marker; use the pinned
    # COMMIT_SHA in get-manifests.sh (rhoai entry) instead.
    local script
    script=$(curl -fsSL "${raw_base}/hack/scripts/get-manifests.sh" 2>/dev/null) || true
    if [ -n "$script" ]; then
        local sha
        sha=$(sed -n '/rhoai | managed-rhoai)/,/;;/p' <<<"$script" \
            | grep -o '[0-9a-f]\{40\}' | head -1)
        if [ -n "$sha" ]; then
            VENDORED_SOURCE="feast-module-operator@${branch} get-manifests.sh COMMIT_SHA (no marker)"
            VENDORED_COMMIT="$sha"
            return 0
        fi
    fi

    log "ERROR: could not resolve vendored manifests revision for feast-module-operator@${branch}"
    return 1
}

# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------

DRIFT="false"
REPORT_LINES=()

for BRANCH in ${BRANCHES:-rhoai-3.7}; do
    log "checking branch ${BRANCH}"

    image_revision "$BRANCH" || { REPORT_LINES+=("| ${BRANCH} | error | could not resolve image revision |"); DRIFT="true"; continue; }
    vendored_revision "$BRANCH" || { REPORT_LINES+=("| ${BRANCH} | error | could not resolve vendored manifests revision |"); DRIFT="true"; continue; }

    log "image revision:     ${IMAGE_COMMIT} (${IMAGE_SOURCE})"
    log "vendored revision:  ${VENDORED_COMMIT} (${VENDORED_SOURCE})"

    if [ "$IMAGE_COMMIT" = "$VENDORED_COMMIT" ]; then
        STATUS="✅ in sync"
        DETAIL="image and vendored manifests both at \`${IMAGE_COMMIT:0:12}\`"
    else
        STATUS="❌ drift"
        DRIFT="true"
        DETAIL="image at \`${IMAGE_COMMIT:0:12}\` (${IMAGE_SOURCE}) vs vendored manifests at \`${VENDORED_COMMIT:0:12}\` (${VENDORED_SOURCE}). Diff operator config: \`git diff ${VENDORED_COMMIT} ${IMAGE_COMMIT} -- infra/feast-operator/config\`"
    fi

    REPORT_LINES+=("| ${BRANCH} | ${STATUS} | ${DETAIL} |")
done

REPORT=$(
    {
        echo "| Branch | Result | Detail |"
        echo "|---|---|---|"
        printf '%s\n' "${REPORT_LINES[@]}"
        echo
        echo "_Non-blocking notification from the nightly Feature Store revision drift check. The blocking gate is tracked in RHAI-139123._"
    }
)

# Emit outputs for the workflow (multiline-safe).
{
    echo "drift=${DRIFT}"
    echo "report<<EOF_DRIFT_REPORT"
    echo "${REPORT}"
    echo "EOF_DRIFT_REPORT"
} >> "$GITHUB_OUTPUT"

# Always succeed: this is a notification, not a gate.
log "done (drift=${DRIFT})"
exit 0
