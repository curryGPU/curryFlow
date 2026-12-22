#!/bin/bash
# 在 bwrap 里起 bridge：代码树只读，只有 dsh/ 可写；家目录是空的 tmpfs，碰不到 ~/.ssh 等。
# 通过环境变量 DSH_CODE_DIRS（冒号分隔的路径列表）指定要只读挂载的代码目录。
H=$HOME; D=$(cd "$(dirname "$0")" && pwd)
RO_BINDS=()
IFS=':' read -r -a _dirs <<< "${DSH_CODE_DIRS:-}"
for dir in "${_dirs[@]}"; do
  [ -n "$dir" ] && [ -d "$dir" ] && RO_BINDS+=(--ro-bind "$dir" "$dir")
done
[ -d "$H/miniconda3" ] && RO_BINDS+=(--ro-bind "$H/miniconda3" "$H/miniconda3")
exec nice -n 10 bwrap --die-with-parent --unshare-pid \
  --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 --symlink usr/bin /bin --symlink usr/sbin /sbin \
  --ro-bind /etc /etc --ro-bind /run/systemd/resolve /run/systemd/resolve --proc /proc --dev /dev --tmpfs /tmp --tmpfs "$H" \
  "${RO_BINDS[@]}" \
  --bind "$D" "$D" --chdir "$D" \
  "$D/.venv/bin/python3" "$D/bridge.py"
