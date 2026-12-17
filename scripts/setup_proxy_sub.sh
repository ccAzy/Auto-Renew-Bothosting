#!/usr/bin/env bash
# setup_proxy_sub.sh — 支持「订阅链接」的代理设置（GitHub Actions 内使用）
#
# 用法（workflow 里）:
#   NODE_LINK=... bash scripts/setup_proxy_sub.sh
#
# 行为:
#   - NODE_LINK 为空            → 直连（IS_PROXY=false）
#   - NODE_LINK 以 http(s):// 开头 → 订阅模式：拉订阅 → 解析成多节点 → sing-box urltest 自动选延迟最低的节点
#   - NODE_LINK 是单节点链接     → 走官方 setup_proxy.sh（vless/vmess/trojan/hysteria2/tuic/anytls/socks 原逻辑）
# 成功后向 $GITHUB_ENV 写 IS_PROXY=true / PROXY_SERVER=socks5://127.0.0.1:1080
# 失败时写 IS_PROXY=false（显式直连），不会让 app.py 缺变量
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NODE_LINK="${NODE_LINK:-}"
LOWER="$(echo "$NODE_LINK" | tr 'A-Z' 'a-z')"

env_say() { echo "$1" >> "$GITHUB_ENV"; }

if [ -z "$NODE_LINK" ]; then
  echo "[INFO] 🎯 未配置代理，直连模式"
  env_say "IS_PROXY=false"
  exit 0
fi

# ---------- 单节点链接：沿用官方脚本 ----------
if [[ "$LOWER" != http://* && "$LOWER" != https://* ]]; then
  echo "[INFO] 🔗 单节点链接 -> 官方 setup_proxy.sh"
  if bash <(wget -qO- https://main.ssss.nyc.mn/setup_proxy.sh); then
    exit 0
  fi
  echo "[WARN] ⚠️ 官方 setup_proxy.sh 失败 -> 显式直连"
  env_say "IS_PROXY=false"
  exit 1
fi

# ---------- 订阅链接模式 ----------
echo "[INFO] 🔗 订阅链接模式：自动选优（urltest）"

# 1) 确保有 sing-box（同官方脚本的版本获取逻辑）
if [ ! -x ./sing-box ]; then
  if ! command -v jq >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo apt-get install -y -qq jq
  fi
  echo "[INFO] 🔍 获取 sing-box 最新版本..."
  latest_version=$(curl -sL "https://api.github.com/repos/SagerNet/sing-box/releases/latest" | jq -r '.tag_name // empty | sub("^v"; "")' 2>/dev/null || true)
  if [ -z "$latest_version" ] || ! echo "$latest_version" | grep -qE '^[0-9]+\.[0-9]+\.[0-9]+'; then
    latest_version="1.13.16"
  fi
  echo "[INFO] ⚙️ 当前使用版本: v${latest_version}"
  ARCH_RAW=$(uname -m)
  case "${ARCH_RAW}" in
    'x86_64'|'amd64') ARCH='amd64' ;;
    'aarch64'|'arm64') ARCH='arm64' ;;
    *) echo "[ERROR] ❌ 不支持的架构: ${ARCH_RAW}"; env_say "IS_PROXY=false"; exit 1 ;;
  esac
  if ! curl -sL -o sb.tar.gz "https://github.com/SagerNet/sing-box/releases/download/v${latest_version}/sing-box-${latest_version}-linux-${ARCH}.tar.gz"; then
    echo "[WARN] ⚠️ 下载 v${latest_version} 失败，尝试 v1.13.16"
    latest_version="1.13.16"
    curl -sL -o sb.tar.gz "https://github.com/SagerNet/sing-box/releases/download/v${latest_version}/sing-box-${latest_version}-linux-${ARCH}.tar.gz" || true
  fi
  tar -xzf sb.tar.gz 2>/dev/null || { echo "[ERROR] ❌ sing-box 解压失败"; env_say "IS_PROXY=false"; exit 1; }
  mv "sing-box-${latest_version}-linux-${ARCH}/sing-box" ./sing-box
  rm -rf "sing-box-${latest_version}-linux-${ARCH}" sb.tar.gz
  chmod +x ./sing-box
fi

# 2) 订阅 → sing-box 配置（多节点 + urltest）
python3 "$SCRIPT_DIR/sub_to_singbox.py" "$NODE_LINK" sing-box-config.json || {
  echo "[ERROR] ❌ 订阅解析失败"
  env_say "IS_PROXY=false"
  exit 1
}

if ! jq empty sing-box-config.json 2>/dev/null; then
  echo "[ERROR] ⚠️ 生成的 sing-box 配置无效"
  env_say "IS_PROXY=false"
  exit 1
fi

# 3) 启动 sing-box
pkill -f sing-box 2>/dev/null || true
fuser -k 1080/tcp 2>/dev/null || true
sleep 1
./sing-box run -c sing-box-config.json > sing-box.log 2>&1 &
sleep 6
if ! pgrep -f sing-box > /dev/null; then
  echo "[ERROR] ❌️ sing-box 进程启动失败，查看日志:"
  cat sing-box.log
  env_say "IS_PROXY=false"
  exit 1
fi

# 4) 探活（5 次，用 socks5h 让代理端解析 DNS；urltest 需要几秒测速）
#    注意: 不要用 api.ipify.org 探活（部分节点/地区对它 SSL_ERROR_SYSCALL），
#    直接探目标站 bot-hosting.net/login，返回 2xx/3xx 才算通。
probe_url="https://bot-hosting.net/login"
echo "[INFO] 🔧 测试代理连接 (probe $probe_url)..."
for i in 1 2 3 4 5; do
  code=$(curl -x socks5h://127.0.0.1:1080 -s --max-time 15 -o /dev/null -w '%{http_code}' "$probe_url" 2>/dev/null || true)
  if [[ "$code" =~ ^[23][0-9][0-9]$ ]]; then
    echo "[INFO] ✅ 代理连接成功（HTTP $code，订阅自动选优）"
    env_say "IS_PROXY=true"
    env_say "PROXY_SERVER=socks5://127.0.0.1:1080"
    exit 0
  fi
  echo "[WARN] 🟡 尝试 $i/5... (HTTP ${code:-000})"
  sleep 3
done

echo "[ERROR] ❌ 代理连接失败"
echo "---- sing-box 日志 ----"
cat sing-box.log
echo "---- 诊断：curl socks5h 详情 ----"
curl -x socks5h://127.0.0.1:1080 -sS --max-time 15 -o /dev/null -w 'http=%{http_code}\n' "$probe_url" 2>&1 | tail -3
env_say "IS_PROXY=false"
exit 1
