#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

architecture=$(uname -m)
platform="manylinux_2_34_${architecture}"
(
    cd python
    python -m build --wheel --outdir dist/raw
    python -m auditwheel repair --plat "$platform" --only-plat --wheel-dir dist dist/raw/*.whl
)

wheels=(python/dist/*.whl)
if [[ ${#wheels[@]} -ne 1 || ${wheels[0]:-} != *"-${platform}.whl" ]]; then
    printf 'Expected exactly one repaired %s wheel in python/dist.\n' "$platform" >&2
    exit 1
fi

wheel=${wheels[0]##*/}
smoke_dir=$(mktemp -d)
trap 'rm -rf -- "$smoke_dir"' EXIT
cp scripts/smoke_python_artifact.py scripts/smoke_python_wheel.py "${wheels[0]}" "$smoke_dir/"
podman run --rm \
    --volume "$smoke_dir:/wheelhouse:ro,Z" \
    "quay.io/pypa/$platform" \
    /opt/python/cp312-cp312/bin/python /wheelhouse/smoke_python_wheel.py "/wheelhouse/$wheel"
