#!/usr/bin/env bash
# Build runtime images before registering Editor execution support.
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"
catalog_tag="catalog-$(python3 -c 'from app.judge_catalog import CATALOG_DIGEST; print(CATALOG_DIGEST[:24])')"
docker build -t "zoj-editor-runtime:$catalog_tag" editor-runtime
docker build -t "zoj-editor-renderer:$catalog_tag" -f editor-runtime/Renderer.Dockerfile editor-runtime
docker image inspect "zoj-editor-runtime:$catalog_tag" "zoj-editor-renderer:$catalog_tag" >/dev/null
printf '%s\n' 'Editor execution images are ready. Recreate the idle judge-agent with its existing Compose environment and CPU/memory limits.'
