#!/usr/bin/env bash
# 验收断网新装和重启。只操作本次创建的匿名卷与容器。
set -euo pipefail
image="${1:?image}"
arch="${2:?architecture}"
container=$(docker run -d --platform "linux/$arch" --network none -e PUID=1068 -e PGID=1068 "$image")
trap 'docker rm -fv "$container" >/dev/null' EXIT

# Web 与后端必须同时就绪，模拟架构的首启迁移允许耗时较长。
wait_until_ready() {
    for attempt in {1..90}; do
        if docker exec "$container" curl -fsS --max-time 3 http://127.0.0.1:3001/health/ready >/dev/null 2>&1; then
            docker exec "$container" sh -ec '
                test "$(curl -fsS http://127.0.0.1:3000/edition.txt)" = lite
                test "$(curl -fsS http://127.0.0.1:3000/version.txt)" = "$(python -c "import version; print(version.FRONTEND_VERSION)")"
                curl -fsS http://127.0.0.1:3000/ >/dev/null
            '
            return 0
        fi
        test "$(docker inspect -f '{{.State.Running}}' "$container")" = true || break
        sleep 3
    done
    echo "$arch: API 未就绪" >&2
    return 1
}

wait_until_ready
docker exec -i -u 1068:1068 "$container" python - <<'PY'
import importlib.util
import shutil
import sysconfig
from pathlib import Path

from app.doctor.dependencies import main
from PIL import features

main(full=True)
assert features.check("avif")
assert Path("app/application/site/sites" + sysconfig.get_config_var("EXT_SUFFIX")).is_file()
assert Path("app/application/site/user.sites.v3.bin").stat().st_size > 0
assert not Path("app/agent").exists()
for name in ("chromium", "chrome", "ffmpeg", "ffprobe", "fpcalc", "rclone", "gcc", "git", "node"):
    assert not shutil.which(name), name
for name in ("playwright", "openai", "anthropic", "mcp", "pypinyin", "Pinyin2Hanzi", "pillow_avif"):
    assert importlib.util.find_spec(name) is None, name
for name in ("smbclient", "mutagen", "moviepilot_rust"):
    assert importlib.util.find_spec(name), name
Path("/config/lite-probe").write_text("persisted", encoding="utf-8")
PY
docker restart -t 135 "$container" >/dev/null
wait_until_ready
test "$(docker exec "$container" cat /config/lite-probe)" = persisted
echo "linux/$arch: 断网启动、依赖探针、Web、API 和重启检查通过"
