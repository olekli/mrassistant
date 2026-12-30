#!/bin/bash
# Linux CI entry point. Run only on a trusted disposable test worker.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
mode=${1:-fast}
case "$mode" in fast|integration|full|cluster|images) ;; *) echo 'Choose fast, integration, cluster, images or full' >&2; exit 2 ;; esac
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
unset PYTHONPATH KUBECONFIG MRASSISTANT_PROTOTYPE_DATABASE_URL OPENAI_API_KEY CODEX_API_KEY MISTRAL_API_KEY
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-"$PWD/target"}
export CARGO_INCREMENTAL=${CARGO_INCREMENTAL:-0}
[[ "$CARGO_TARGET_DIR" = /* ]]
assets=${MRA_TEST_TOOLS:-}
if [[ -n "$assets" ]]; then
    export KUBEBUILDER_ASSETS="$assets/controller-tools/envtest"
    export MRA_TEST_UPLOAD_PYTHON="$assets/wasi"
    export PATH="$assets:$PATH"
fi
client="$CARGO_TARGET_DIR/debug/mrassistant"
gateway="$CARGO_TARGET_DIR/debug/mrassistant-gateway"
broker="$CARGO_TARGET_DIR/debug/inference-broker"
base="$PWD/deploy/base"
exercise_suite() {
    printf '\nChecking %s\n' "$*"
    timeout --kill-after=20s 15m "$@"
}
if [[ $mode == fast || $mode == full ]]; then
    cargo fmt --check
    make -C inference-broker check
    python3 -IB release/check.py
    python3 -IB release/examples.py
    python3 -IB tests/install/render_check.py
    python3 -IB tests/install/operations_check.py
    python3 -IB tests/install/release_check.py
    ./deploy/mractl --help >/dev/null
    for target in desktop gateway prototype-server all; do
        case "$target" in
            desktop) args=() ;;
            all) args=(--all-features) ;;
            *) args=(--no-default-features --features "$target") ;;
        esac
        cargo clippy --locked "${args[@]}" --all-targets -- -D warnings
        cargo test --locked "${args[@]}"
    done
    make -C inference-broker test
    for suite in tests/test_*.py tests/context_sessions/test_*.py tests/gateway/{reconnect,upload_journal}.py adapters/mistral-embeddings-adapter/test_server.py tests/prototype_reading.py; do
        if [[ $suite != tests/test_slack_state.py ]]; then
            exercise_suite python3 -B "$suite"
        fi
    done
fi
if [[ $mode == integration || $mode == full ]]; then
    for tool in docker traefik tmux notmuch pdftotext neomutt; do command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 1; };done
    test -f "${MRA_TEST_UPLOAD_PYTHON:?Set MRA_TEST_TOOLS}/python.cwasm"
    if [[ $mode == integration ]]; then
        make -C inference-broker test
        exercise_suite python3 -B tests/test_upload_python.py
    fi
    cargo build --locked --all-features
    "$client" app --help >/dev/null
    exercise_suite python3 -B tests/test_slack_state.py "$client"
    exercise_suite python3 -B tests/gateway/runtime.py "$client"
    for suite in tests/prototype{_live,_broker,_settings,_email_me,_accounts,_drafts,_routing,_todoist,_finance,_similarity,_backfill,_triage,_navigation,_slack,_orders,_planning,_sessions,_sandbox,_neomutt,}.py tests/context_sessions/{state,fleet,upgrade}.py; do
        args=()
        if grep -q -- '--deployment-base' "$suite"; then args+=(--deployment-base "$base"); fi
        if [[ "$suite" == *prototype_broker.py ]]; then args+=(--broker "$broker"); fi
        if [[ "$suite" == *upgrade.py ]]; then
            args+=(--old "${MRA_OLD_SERVER:-$client}" --old-base "${MRA_OLD_BASE:-$base}")
        fi
        exercise_suite python3 -B "$suite" "$client" "${args[@]}"
    done
    for suite in exercise migration recovery through_state; do
        args=()
        if [[ "$suite" == through_state ]]; then args+=(--deployment-base "$base"); fi
        exercise_suite python3 -B "tests/gateway/$suite.py" --gateway "$gateway" --client "$client" --traefik "$(command -v traefik)" "${args[@]}"
    done
    exercise_suite bash tests/gateway/keyring.sh "$client" "$gateway" "$(command -v traefik)"
fi
if [[ $mode == cluster || $mode == full ]]; then
    for suite in tests/context_sessions/api_server.py tests/gateway/kubernetes_api.py; do
        exercise_suite python3 -IB "$suite" --assets "${KUBEBUILDER_ASSETS:?Set MRA_TEST_TOOLS}"
    done
fi
if [[ $mode == images ]]; then
    dir=${MRA_TEST_IMAGES:?Specify the two-provider image bundle}
    key=${MRA_TEST_KEY:?Specify the trusted PUBLIC signing key}
    run=$(python3 -IB -c 'import secrets; print(secrets.token_hex(8))')
    staged=()
    cleanup_provider_images() {
        for tag in "${staged[@]}"; do
            docker image rm "$tag" > /dev/null || echo "Please clear test tag $tag" >&2
        done
    }
    trap cleanup_provider_images EXIT
    for role in codex vibe; do
        digest=$(sha256sum "$dir/$role.oci.tar" |cut -c1-16)
        tag="mrassistant-lab-$role:$digest-$run"
        if docker image inspect "$tag" > /dev/null 2>&1; then
            echo "Test tag already exists. Use a fresh test runner." >&2
            exit 1
        fi
        python3 -IB tests/install/docker_archive.py "$dir" "$key" "$role" --run "$run" | docker image load
        staged+=("$tag")
        exercise_suite bash tests/context_sessions/provider.sh "$role" "$tag"
    done
fi
echo "Passed $mode checks"
