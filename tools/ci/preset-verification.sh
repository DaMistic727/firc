#!/usr/bin/env bash
set -euo pipefail

self="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"
driver="$(dirname "$self")/preset-verification.py"
root="$RUNNER_TEMP/firc-verify"

prepare_trees() {
  git merge-base --is-ancestor "$BASE_SHA" "$CANDIDATE_SHA"
  git merge-base --is-ancestor "$CANDIDATE_SHA" HEAD
  git worktree add --detach "$root/base" "$BASE_SHA"
  git worktree add --detach "$root/candidate" "$CANDIDATE_SHA"
}

backend() {
  local output="$root/backend"
  mkdir -p "$output"
  prepare_trees
  {
    uname -a
    gcc --version
    dpkg-query -W clang-tidy cppcheck busybox-static libpcre2-dev libyaml-dev libmnl-dev libcjson-dev libcurl4-openssl-dev zlib1g-dev
  } > "$output/environment.txt"

  local case_name variant result=0
  local -a provider_cases=(
    catalog_passes_its_providers_on
    provider_catalog_is_fetched_beside_the_index_and_kept_apart
    provider_catalog_refuses_a_bad_id
    provider_catalog_refuses_another_providers_sources
    provider_catalog_requires_an_index_entry
    provider_catalogs_recycle_idle_slots
  )
  for variant in base candidate; do
    git -C "$root/$variant" rev-parse HEAD > "$output/$variant.sha"
    if ! make -C "$root/$variant/src/backend-c" -j6 CFLAGS_EXTRA=-Werror \
        2>&1 | tee "$output/$variant-build.log"; then
      result=1
    fi
    if make -C "$root/$variant/src/backend-c" -j6 CFLAGS_EXTRA=-Werror test \
        2>&1 | tee "$output/$variant-test.log"; then
      printf '%s make test PASS\n' "$variant" | tee -a "$output/status.txt"
    else
      printf '%s make test FAIL\n' "$variant" | tee -a "$output/status.txt"
      result=1
    fi
    awk '/^== / { binary=$2 } match($0, /FAIL [^ :]+:/) {
      print binary, substr($0, RSTART+5, RLENGTH-6)
    }' "$output/$variant-test.log" | LC_ALL=C sort -u > "$output/$variant-failures.txt"
  done
  {
    printf '\nNamed failures only on candidate\n'
    LC_ALL=C comm -13 "$output/base-failures.txt" "$output/candidate-failures.txt"
    printf '\nNamed failures only on base\n'
    LC_ALL=C comm -23 "$output/base-failures.txt" "$output/candidate-failures.txt"
  } | tee "$output/failure-diff.txt"

  local endpoint="$root/candidate/src/backend-c/build/host/tests/test_group_lists_api"
  if [[ ! -x "$endpoint" ]]; then
    printf '%s\n' 'Provider tests could not run: endpoint test binary unavailable' | tee -a "$output/status.txt"
    return 1
  fi
  for case_name in "${provider_cases[@]}"; do
    local log="$output/provider-$case_name.log"
    if "$endpoint" -v -t "$case_name" 2>&1 | tee "$log" &&
        grep -qF "PASS $case_name:" "$log" && [[ "$(grep -c '^PASS ' "$log")" == 1 ]]; then
      printf 'provider %s PASS\n' "$case_name" | tee -a "$output/status.txt"
    else
      printf 'provider %s FAIL\n' "$case_name" | tee -a "$output/status.txt"
      result=1
    fi
  done
  return "$result"
}

official_step() {
  local name="$1" file="$RUNNER_TEMP/official-step.sh"
  /usr/bin/python3 "$driver" official-step "$name" > "$file"
  bash --noprofile --norc -e "$file"
}

entware_one() {
  local variant="$1"
  local output="$root/entware/$variant"
  local sandbox="$root/container-$variant"
  local cache="$root/entware-dl"
  mkdir -p "$output" "$sandbox"
  cd "$root/$variant"
  git rev-parse HEAD > "$output/commit.txt"
  cp "config/entware/$FIRC_TARGET.config" .config

  export RUNNER_TEMP="$sandbox" GITHUB_OUTPUT="$sandbox/official-output" RELEASE_TAG=""
  export FIRC_ARTIFACTS="$sandbox/firc-artifacts-$FIRC_TARGET"
  local feed="$sandbox/firc-feed-$FIRC_TARGET"
  official_step 'Prepare Entware package feed'
  /usr/bin/python3 "$driver" capture-hook "$feed/firc/Makefile"
  cp .build/entware-package.env "$output/package.env"
  node --version > "$output/node.txt"
  npm --version >> "$output/node.txt"
  /usr/bin/python3 "$driver" frontend-deps src/frontend/node_modules > "$output/frontend-deps.json"
  node -p "require('./src/frontend/node_modules/vite/package.json').version" >> "$output/node.txt"

  rm -f "$cache"/firc-*
  sudo chown -R 1000:1000 "$FIRC_ARTIFACTS" "$feed" "$cache"
  trap 'sudo chown -R "$(id -u):$(id -g)" "$FIRC_ARTIFACTS" "$feed" "$cache"; if [[ -d "$FIRC_ARTIFACTS/logs" ]]; then cp -a "$FIRC_ARTIFACTS/logs" "$output/sdk-logs"; fi' EXIT
  docker run --rm \
    -v "$PWD/tools/ci/entware-sdk/build.sh:/bin/entrypoint:ro" \
    -v "$cache:/builder/dl" \
    -v "$FIRC_SDK:/sdk/sdk.tar.zst:ro" \
    -v "$PWD/tools/ci/entware-sdk/feeds.conf:/sdk/feeds.conf:ro" \
    -v "$FIRC_ARTIFACTS:/artifacts" \
    -v "$feed:/feed" \
    -w /builder \
    "$FIRC_WORKER_ID" \
    /bin/entrypoint
  official_step "Fail on warnings in firc's own code"
  official_step 'Collect and verify package'
  local -a packages=(.build/firc_*.ipk)
  [[ "${#packages[@]}" == 1 && -f "${packages[0]}" ]]
  cp "${packages[0]}" "$output/firc.ipk"
  cp "$FIRC_ARTIFACTS/fircd.unstripped" "$output/fircd.unstripped"
}

entware() {
  local output="$root/entware"
  local worker='ghcr.io/openwrt/buildbot/buildworker-v3.11.3:latest'
  local sdk_release='v2026.10.19'
  mkdir -p "$output" "$root/entware-dl"
  git diff --exit-code "$BASE_SHA" "$CANDIDATE_SHA" -- \
    .github/workflows/build.yml Makefile config tools/ci/entware-package tools/ci/entware-sdk \
    src/backend-c/Makefile src/frontend/package-lock.json src/frontend/package.json src/tunvless
  git fetch --no-tags https://github.com/hoaxisr/firc.git 'refs/tags/*:refs/tags/*'
  prepare_trees
  local sums="$root/base/tools/ci/entware-sdk/SHA256SUMS"
  local sha asset
  read -r sha asset < <(awk -v prefix="entware-sdk-${FIRC_TARGET%_kn}_" 'index($2, prefix)==1 {print $1, $2}' "$sums")
  export FIRC_SDK="$root/$asset"
  curl -fsSL --retry 3 -o "$FIRC_SDK" \
    "https://github.com/ownik/entware-sdk/releases/download/$sdk_release/$asset"
  printf '%s  %s\n' "$sha" "$FIRC_SDK" | sha256sum --check
  docker pull "$worker"
  export FIRC_WORKER_ID
  FIRC_WORKER_ID="$(docker image inspect --format '{{.Id}}' "$worker")"
  {
    printf 'Target %s\nSDK %s %s %s\nWorker %s %s\n' "$FIRC_TARGET" "$sdk_release" "$asset" "$sha" "$worker" "$FIRC_WORKER_ID"
    docker image inspect --format '{{json .RepoDigests}}' "$worker"
    uname -a
  } > "$output/environment.txt"
  local variant result=0
  for variant in base candidate; do
    if ! bash "$self" entware-one "$variant" 2>&1 | tee "$output/$variant-build.log"; then
      result=1
    fi
  done
  if (( result != 0 )); then return "$result"; fi
  /usr/bin/python3 "$driver" compare "$output" | tee "$output/comparison.md"
  cat "$output/comparison.md" >> "$GITHUB_STEP_SUMMARY"
}

case "${1:-}" in
  backend) backend ;;
  entware) entware ;;
  entware-one) entware_one "$2" ;;
  *) printf 'Usage: %s backend|entware\n' "$0" >&2; exit 2 ;;
esac
