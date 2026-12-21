#!/usr/bin/env bash
set -euo pipefail

# Reproducible build and digest verification for OpenShell WASM bundles (wasm32-wasip2).
# Requires Rust 1.98+ with the wasm32-wasip2 target installed.
# Usage:
#   ./bundles/build-openshell-bundles.sh [--update-manifests]

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="wasm32-wasip2"
UPDATE_MANIFESTS=false

if [[ "${1:-}" == "--update-manifests" ]]; then
    UPDATE_MANIFESTS=true
elif [[ -n "${1:-}" ]]; then
    echo "ERROR: unknown argument: $1" >&2
    echo "Usage: $0 [--update-manifests]" >&2
    exit 1
fi

HAS_WASM_TOOLS=false
if command -v wasm-tools >/dev/null 2>&1; then
    HAS_WASM_TOOLS=true
fi

build_bundle() {
    local bundle_dir="$1"
    local crate_lib="$2"
    local out_name="$3"

    local out_dir="${bundle_dir}/svc-openshell"
    local out_wasm="${out_dir}/${out_name}.wasm"
    local target_dir="${CARGO_TARGET_DIR:-${bundle_dir}/target}"

    echo "==> Building ${out_name} (${TARGET}, release)..."
    (
        cd "${bundle_dir}"
        cargo build --target "${TARGET}" --release --target-dir "${target_dir}"
    )

    local built_wasm="${target_dir}/${TARGET}/release/${crate_lib}.wasm"
    if [[ ! -f "${built_wasm}" ]]; then
        echo "ERROR: expected wasm artifact not found at ${built_wasm}" >&2
        exit 1
    fi

    mkdir -p "${out_dir}"
    cp "${built_wasm}" "${out_wasm}"

    if [[ "${HAS_WASM_TOOLS}" == "true" ]]; then
        echo "==> Validating ${out_wasm} with wasm-tools..."
        wasm-tools validate --features all "${out_wasm}"
    else
        echo "WARN: wasm-tools not installed; skipping optional wasm-tools validate for ${out_name}" >&2
    fi

    local digest
    digest="$(
        cd "${out_dir}"
        sha256sum "${out_name}.wasm" > "${out_name}.wasm.sha256"
        sha256sum -c "${out_name}.wasm.sha256" >&2
        awk '{print $1}' "${out_name}.wasm.sha256"
    )"

    if [[ "${UPDATE_MANIFESTS}" == "true" ]]; then
        sed -i -E "s|^([[:space:]]*sha256:[[:space:]]*)\"[^\"]*\"|\1\"${digest}\"|" \
            "${bundle_dir}/bundle.yaml" \
            "${out_dir}/manifest.yaml"
    fi

    local bundle_yaml_sha manifest_yaml_sha
    bundle_yaml_sha="$(awk '/^[[:space:]]*sha256:/ { gsub(/"/, "", $2); print $2; exit }' "${bundle_dir}/bundle.yaml")"
    manifest_yaml_sha="$(awk '/^[[:space:]]*sha256:/ { gsub(/"/, "", $2); print $2; exit }' "${out_dir}/manifest.yaml")"

    if [[ "${bundle_yaml_sha}" != "${digest}" ]]; then
        echo "ERROR: ${bundle_dir}/bundle.yaml sha256 (${bundle_yaml_sha}) != built digest (${digest})" >&2
        echo "Hint: run $0 --update-manifests to sync digests." >&2
        exit 1
    fi
    if [[ "${manifest_yaml_sha}" != "${digest}" ]]; then
        echo "ERROR: ${out_dir}/manifest.yaml sha256 (${manifest_yaml_sha}) != built digest (${digest})" >&2
        echo "Hint: run $0 --update-manifests to sync digests." >&2
        exit 1
    fi

    echo "OK: ${out_wasm} sha256=${digest}"
}

build_bundle "${SCRIPT_DIR}/service/openshell" "openshell_service" "openshell-service"
build_bundle "${SCRIPT_DIR}/app/openshell" "openshell_app" "openshell-app"

echo "==> All OpenShell WASM bundles built and verified."
