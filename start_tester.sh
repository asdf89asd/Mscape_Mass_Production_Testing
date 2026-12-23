#!/usr/bin/env bash
# Jetson 多型号产测上位机 - 一键启动脚本（支持前台弹窗或 --daemon 后台常驻）
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${PORT:-8686}"
NO_BROWSER="${NO_BROWSER:-0}"
DAEMON_MODE=0

for arg in "$@"; do
    case "$arg" in
        --daemon) DAEMON_MODE=1; NO_BROWSER=1 ;;
        --no-browser) NO_BROWSER=1 ;;
    esac
done

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    exec sudo PORT="$PORT" NO_BROWSER="$NO_BROWSER" bash "$0" "$@"
fi

cd "$DIR"
mkdir -p "$DIR/logs" "$DIR/assets"
PID_FILE="$DIR/logs/server.pid"

# 隔离 Conda / 虚拟环境干扰，优先选用系统 /usr/bin/python3（适配 Ubuntu 18.04~24.04 / Py3.6~3.14）
pick_python() {
    if [[ -x /usr/bin/python3 ]]; then
        echo "/usr/bin/python3"
        return 0
    fi
    for py in python3 python3.12 python3.11 python3.10 python3.9 python3.8 python3.7 python3.6; do
        if command -v "$py" >/dev/null 2>&1; then
            command -v "$py"
            return 0
        fi
    done
    echo "python3"
}
PY_BIN="$(pick_python)"

# 若旧实例正在运行，先按 PID 文件安全停止
if [[ -f "$PID_FILE" ]]; then
    OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$OLD_PID" ]] && kill -0 "$OLD_PID" 2>/dev/null; then
        kill "$OLD_PID" 2>/dev/null || true
        sleep 0.3
    fi
fi

if [[ "$DAEMON_MODE" == "1" ]]; then
    setsid -f env -u PYTHONHOME -u CONDA_PREFIX "$PY_BIN" "$DIR/server.py" --host 0.0.0.0 --port "$PORT" >"$DIR/logs/server_stdout.log" 2>&1 </dev/null
    sleep 0.5
    pgrep -f "$DIR/server.py" | head -n 1 > "$PID_FILE" || true
    for _ in $(seq 1 20); do
        if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
            echo ">>> 后台服务已就绪: http://127.0.0.1:${PORT}"
            exit 0
        fi
        sleep 0.3
    done
    echo "错误: 服务启动超时，请查看 $DIR/logs/server_stdout.log" >&2
    exit 1
fi

echo ">>> 启动 Jetson 产测上位机服务 (端口: $PORT, Python: $PY_BIN)..."
env -u PYTHONHOME -u CONDA_PREFIX "$PY_BIN" "$DIR/server.py" --host 0.0.0.0 --port "$PORT" &
SERVER_PID=$!
echo "$SERVER_PID" > "$PID_FILE"

cleanup() {
    kill "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
        break
    fi
    sleep 0.3
done

if [[ "$NO_BROWSER" != "1" ]]; then
    DESKTOP_USER="${SUDO_USER:-mscape}"
    if id "$DESKTOP_USER" >/dev/null 2>&1; then
        U_UID="$(id -u "$DESKTOP_USER" 2>/dev/null || echo 1000)"
        U_HOME="$(eval echo "~$DESKTOP_USER" 2>/dev/null || echo "/home/$DESKTOP_USER")"
        XAUTH_VAL=""
        for cand in "/run/user/${U_UID}/gdm/Xauthority" "${U_HOME}/.Xauthority"; do
            if [[ -r "$cand" ]]; then
                XAUTH_VAL="$cand"
                break
            fi
        done
        su - "$DESKTOP_USER" -c "DISPLAY=${DISPLAY:-:0} XAUTHORITY='${XAUTH_VAL}' nohup env -u PYTHONHOME '$PY_BIN' '${DIR}/desktop_app.py' 'http://127.0.0.1:${PORT}' >/dev/null 2>&1 &" || true
    fi
fi

wait "$SERVER_PID"
