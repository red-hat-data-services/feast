# Feature Store source-revision contract (RHAI-7693 consumption)

This document explains how the Feature Store (Feast) operator image and its
bundle/CRD artifacts are kept at the same source revision, how release owners
validate that contract, and which gaps remain.

Background: [RHAI-7693](https://redhat.atlassian.net/browse/RHAI-7693) made
operator/bundle generation atomic for the platform (`rhods-operator`) by
generating bundle CRDs from the exact source commit embedded in the operator
image's OCI labels. The Feature Store **consumes** the same contract — it does
not run a parallel bundle pipeline. This page is tracked by
[RHAI-57591](https://redhat.atlassian.net/browse/RHAI-57591).

## How Feature Store is shipped

Feature Store has **no OLM bundle component** of its own. Its artifacts flow
through the platform module-operator mechanism:

1. **Operator image** — built by the Konflux component `odh-feast-operator-v3-7`
   in this repository (branch `rhoai-3.7`), via the shared
   `multi-arch-container-build.yaml` pipeline from `konflux-central`.
   The pipeline injects the revision metadata the contract relies on:
   - OCI labels `git.url` and `git.commit` on the image manifest
   - an additional per-commit tag `rhoai-3.7-<commit-sha>` alongside the
     floating `rhoai-3.7` tag
2. **Bundle/CRD artifacts** — the FeatureStore CRD, RBAC and overlays under
   `infra/feast-operator/config` are **vendored** into the
   [`feast-module-operator`](https://github.com/red-hat-data-services/feast-module-operator)
   repository at `config/manifests/feastoperator/`, pinned to a single commit:
   - `hack/scripts/get-manifests.sh` holds the pinned `COMMIT_SHA` and refuses
     to serve stale content
   - `.manifest-source-commit` records the commit the vendored tree was
     fetched from (provenance marker)
   - `.manifest-content-sha256` records a content digest of the vendored tree,
     so a stale marker cannot hide later edits
3. **Deployment** — the feast-module-operator (an ODH v2 platform module)
   renders those vendored manifests and substitutes the operator image at
   deploy time through `params.env`: `RELATED_IMAGE_FEAST_OPERATOR` is mapped
   to the platform-level `RELATED_IMAGE_ODH_FEAST_OPERATOR_IMAGE`, whose digest
   is pinned by RHOAI-Build-Config during bundle/chart processing.

The contract therefore reduces to one invariant:

> The `git.commit` OCI label of the deployed `odh-feast-operator-rhel9` image
> digest must equal the vendored `.manifest-source-commit` in the shipped
> feast-module-operator image.

## Validation steps for release owners

Run these against the release candidate (e.g. `rhoai-3.7-ea.N` / GA):

1. **Resolve the deployed image digest and its source revision:**

   ```bash
   DIGEST=$(skopeo inspect --format '{{.Digest}}' \
     docker://quay.io/rhoai/odh-feast-operator-rhel9:rhoai-3.7)
   skopeo inspect docker://quay.io/rhoai/odh-feast-operator-rhel9@${DIGEST} \
     | jq '.Labels["git.commit"], .Labels["git.url"]'
   ```

   Alternatively, the per-commit tag encodes the revision directly:
   `rhoai-3.7-<commit-sha>`. The catalog pins
   (`ODH_FEAST_OPERATOR_GIT_COMMIT` in
   `RHOAI-Build-Config/catalog/<release>/catalog_build_args.map`) must match
   this commit.

2. **Read the vendored manifests revision** in the feast-module-operator
   commit shipped for the same release (pinned as
   `ODH_FEAST_MODULE_OPERATOR_GIT_COMMIT` in the same map):

   ```bash
   git cat-file -p <module-operator-commit>:config/manifests/feastoperator/.manifest-source-commit
   ```

   For releases where the marker is absent, use the `COMMIT_SHA` pinned in
   `hack/scripts/get-manifests.sh` at that commit instead.

3. **Verify the two commits match.** If they differ, diff the operator config
   between them before shipping:

   ```bash
   git diff <image-commit> <manifests-commit> -- infra/feast-operator/config
   ```

   Any change to `crd/bases/`, `rbac/`, or the overlays means the shipped CRDs
   and the operator binary can drift — the same failure class as
   RHOAIENG-99665 (platform CRD missing a field present in the binary).

4. **Verify vendored content integrity** (guards against post-vendor edits):

   ```bash
   cd feast-module-operator
   hack/scripts/get-manifests.sh   # warns or re-fetches on digest mismatch
   ```

5. **Nightly:** the floating `rhoai-3.7` tag moves with every push. Repeat
   steps 1–3 against the nightly bundle/chart output, comparing the image
   digest actually referenced in the processed chart (not just the tag).
   The nightly workflow `.github/workflows/fs-revision-drift-check.yml`
   automates the tag-vs-marker comparison and files a `revision-drift`
   issue when they differ.

## Known gaps (tracked as follow-ups, not a parallel pipeline)

- No **blocking** gate compares the deployed image's `git.commit` label against
  the vendored `.manifest-source-commit` — the equivalent of the platform's
  `bundle-processor.py --operator-image-ref` drift check does not exist for
  the vendored-manifest path. A non-blocking nightly companion runs in this
  repository (`.github/workflows/fs-revision-drift-check.yml`): it compares
  both revisions and opens/updates a `revision-drift` GitHub issue when they
  differ, but it does not fail any pipeline. The blocking gate is tracked in
  RHAI-139123.
- The provenance markers (`.manifest-source-commit`, `.manifest-content-sha256`)
  are produced by `get-manifests.sh` but nothing in CI or the release pipeline
  consumes them (the nightly workflow above is the first consumer).
- Related images: in this repository the `rhoai` overlay pins the downstream
  operator image by digest (`quay.io/opendatahub/feast-operator@sha256:…`,
  required because the overlay passes the ODH-only `--metrics-cert-path`
  flag), but `RELATED_IMAGE_FEATURE_SERVER` still defaults to the upstream
  `quay.io/feastdev/feature-server` tag. At deploy time the platform
  substitutes both via the image-param mapping
  (`RELATED_IMAGE_FEAST_OPERATOR` → `RELATED_IMAGE_ODH_FEAST_OPERATOR_IMAGE`,
  `RELATED_IMAGE_FEATURE_SERVER` → `RELATED_IMAGE_ODH_FEATURE_SERVER_IMAGE`),
  whose digests are pinned by RHOAI-Build-Config — the
  `odh-feast-operator-rhel9` / `odh-feature-server-rhel9` entries in the
  bundle-processor repo mappings must be kept in sync. The vendored copy in
  feast-module-operator can lag these in-repo pins (it carried upstream
  `0.67.0` defaults after the repo had moved to digest pins), which the
  provenance markers and the drift check above make visible.
- The `rhai-on-openshift-chart` (chartgen) embeds the feastoperator component;
  its rendered manifests must be regenerated whenever the vendored manifests
  change.

## Validation record

- **3.7 EA1**: contract satisfied — operator image built from `bc948a0e`
  (catalog pin), vendored manifests pinned to `bc948a0e`
  (`get-manifests.sh` at feast-module-operator `20505d83`).
- **rhoai-3.7 line (post-EA1)**: vendored manifests advanced to `d07943c3`
  while the operator image tag tracks branch HEAD — the nightly drift check
  currently reports this as drift (expected until the next release pin
  re-syncs both sides together).
