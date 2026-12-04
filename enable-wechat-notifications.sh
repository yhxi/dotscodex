bash <<'ENABLE_WECHAT_NOTIFICATIONS'
set -euo pipefail
umask 077

service=wechat-dot-tunnel.service
bridge="$HOME/wechat-dot-test/bridge"
config="$bridge/runtime/bridge.json"
profile="$bridge/runtime/tunnel.yaml"
revision=c7d920fc4a7db697e1ebb08b81843cdd51a4cb11
export PATH="$HOME/wechat-dot-test/bin:$HOME/.local/bin:$PATH"

if [[ "$(systemctl show "$service" -p User --value)" != "$(id -un)" ||
      "$(systemctl show "$service" -p WorkingDirectory --value)" != "$bridge" ||
      "$(systemctl show "$service" -p ExecStart --value)" != *"--profile-file $profile"* ]]; then
    echo "现有服务的启动配置与预期不同，未做切换。" >&2
    exit 1
fi
systemctl is-active --quiet "$service"
command -v uv >/dev/null || { echo "找不到 uv。" >&2; exit 1; }

stage=$(mktemp -d "$HOME/wechat-dot-test/notifications.XXXXXX")
echo "准备目录：$stage"
git init -q "$stage/source"
git -C "$stage/source" fetch --depth=1 https://github.com/AndreLYL/wechat2dot.git "$revision"
git -C "$stage/source" checkout -q --detach FETCH_HEAD
uv sync --frozen --extra setup --python 3.11 --directory "$stage/source"
new_python="$stage/source/.venv/bin/python"
"$new_python" -I -m wechat2dot --config "$config" notifications --help >/dev/null

state=$(python3 - "$config" "$profile" "$new_python" "$stage/profile.next" <<'PY'
import json
import re
import shlex
import sys
from pathlib import Path

config, profile, interpreter, output = map(Path, sys.argv[1:])
state = Path(json.loads(config.read_text(encoding="utf-8"))["state_dir"])
database = state / "bridge.sqlite3"
if (state.resolve() != config.parent.resolve() / "state"
        or not state.is_absolute() or database.is_symlink() or not database.is_file()):
    raise SystemExit("Cannot locate the existing bridge database")
if config.is_symlink() or profile.is_symlink():
    raise SystemExit("Expected ordinary bridge configuration files")
contents = profile.read_text(encoding="utf-8")
matches = list(re.finditer(r"(?m)^([ \t]*command:[ \t]*)(.+)$", contents))
if len(matches) != 1:
    raise SystemExit("Expected one MCP command in the current profile")
command_line = matches[0]
old_args = shlex.split(json.loads(command_line.group(2)))
if (len(old_args) != 6 or old_args[1] != "-m"
        or old_args[2] not in {"wechat2dot", "wechat_dot_bridge"}
        or old_args[3:] != ["--config", str(config), "serve"]):
    raise SystemExit("The MCP command differs from the expected bridge layout")
new_args = [str(interpreter), "-I", "-m", "wechat2dot", *old_args[3:]]
new_command = command_line.group(1) + json.dumps(shlex.join(new_args))
output.write_text(contents[:command_line.start()] + new_command + contents[command_line.end():],
                  encoding="utf-8")
print(state)
PY
)

if ! sudo -n true; then
    sudo -v
fi
backup="$stage/rollback"
mkdir -m 700 "$backup"
sudo systemctl stop "$service"

ready_to_restore=0
restore_on_failure() {
    local code=$?
    if (( ready_to_restore )); then
        cp -p "$backup/tunnel.yaml" "$profile"
        for file in bridge.sqlite3 bridge.sqlite3-wal bridge.sqlite3-shm bridge.sqlite3-journal; do
            if [[ -f "$backup/$file" ]]; then
                cp -p "$backup/$file" "$state/$file"
            else
                rm -f -- "$state/$file"
            fi
        done
    fi
    sudo systemctl start "$service"
    exit "$code"
}
trap restore_on_failure ERR

cp -p "$profile" "$backup/tunnel.yaml"
for file in bridge.sqlite3 bridge.sqlite3-wal bridge.sqlite3-shm bridge.sqlite3-journal; do
    if [[ -f "$state/$file" ]]; then
        cp -p "$state/$file" "$backup/$file"
    fi
done
[[ -f "$backup/bridge.sqlite3" ]]
ready_to_restore=1
"$new_python" -I -m wechat2dot --config "$config" notifications --enable
install -m 600 "$stage/profile.next" "$profile.next"
mv -f -- "$profile.next" "$profile"

# Once the new service starts it can process real messages. Keep the backup
# but do not replay a pre-upgrade database automatically after this point.
trap - ERR
echo "升级前备份：$backup"
sudo systemctl start "$service"
systemctl is-active "$service"
ENABLE_WECHAT_NOTIFICATIONS
