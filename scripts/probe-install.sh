#!/bin/sh
# CDT-Management · 流量探针一键安装（vnstat）
#
# 这个文件由面板的 /api/v1/probe/install.sh 下发，服务端会把下面三个占位符
# 就地替换掉。**不要直接执行仓库里的这个文件** —— 占位符没替换时它只会报错退出。
#
#   用法（面板上复制，不要手写）：
#     curl -fsSL -H "Authorization: Bearer <令牌>" <面板地址>/api/v1/probe/install.sh | sudo sh
#
#   可选参数（接在 sh 后面）：
#     sh -s -- --offset 12.5      本月已用量修正（GB）；不填时安装过程会问一次
#     sh -s -- --iface eth0,eth1  手动指定网卡，默认自动识别
#     sh -s -- --reset            清掉本地账本重新累计
#     sh -s -- --save-interval 1  把 vnstat 落库间隔调成 N 分钟（默认 1，0 = 不改）
#     sh -s -- --no-save-interval 不动 vnstat 配置，保持发行版默认的 5 分钟
#     sh -s -- --uninstall        卸载探针，连同 vnstat 一起卸干净
#     sh -s -- --keep-vnstat      卸载时保留 vnstat（本机别处在用时加这个）
#
# 设计要点：
#   * 只做出站请求，不在本机开任何端口，也不需要面板能反向访问到这台机器。
#   * 令牌落在 /etc/cdt-probe/token（0600），不进命令行参数（ps 可见）、不进 URL。
#   * 本地维护 peak 账本：vnstat 的库被删、重装系统后，读数也不会掉回 0。
#   * 同时支持 systemd（Debian/Ubuntu/CentOS）与 OpenRC（Alpine）：
#     有 systemd 用 service+timer，否则用 cron。Alpine 上还兼容 busybox 的
#     crond 和 ip 命令，不要求装 iproute2。
#   * 只依赖 curl 与 jq（都是几百 KB 级），不拉 python3 —— Alpine 上装 python3
#     要 40 MB 以上，为了读一个 JSON 不值。

set -eu

CDT_BASE="__CDT_BASE__"
CDT_TOKEN="__CDT_TOKEN__"
CDT_VERSION="__CDT_VERSION__"

STATE_DIR=/etc/cdt-probe
LIB_DIR=/usr/local/lib/cdt-probe
STATE_FILE=/var/lib/cdt-probe/state.json
VNCONF=/etc/vnstat.conf
VNCONF_BAK=/etc/vnstat.conf.cdt-probe.bak
SERVICE=cdt-probe
CRON_TAG="# cdt-probe (managed by CDT-Management)"

OFFSET="0"
OFFSET_SET=0
IFACE_ARG=""
DO_RESET=0
DO_UNINSTALL=0
KEEP_VNSTAT=0
# 默认把 vnstat 的落库间隔从 5 分钟压到 1 分钟：面板读的是数据库，
# 不落盘就一直看不到新读数。0 = 不动用户配置。
SAVE_INTERVAL=1

log()  { printf '  %s\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*" >&2; }
die()  { printf '  \033[31m✗\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --offset)    OFFSET="${2:-0}"; OFFSET_SET=1; shift 2 ;;
    --offset=*)  OFFSET="${1#*=}"; OFFSET_SET=1; shift ;;
    --iface)     IFACE_ARG="${2:-}"; shift 2 ;;
    --iface=*)   IFACE_ARG="${1#*=}"; shift ;;
    --reset)     DO_RESET=1; shift ;;
    --save-interval)
      case "${2:-}" in
        ''|*[!0-9]*) die "--save-interval 需要一个整数分钟（0 表示不改）" ;;
      esac
      [ "$2" -le 60 ] || die "--save-interval 最大 60 分钟"
      SAVE_INTERVAL="$2"; shift 2 ;;
    --save-interval=*)
      case "${1#*=}" in
        ''|*[!0-9]*) die "--save-interval 需要一个整数分钟（0 表示不改）" ;;
      esac
      [ "${1#*=}" -le 60 ] || die "--save-interval 最大 60 分钟"
      SAVE_INTERVAL="${1#*=}"; shift ;;
    --no-save-interval) SAVE_INTERVAL=0; shift ;;
    --uninstall) DO_UNINSTALL=1; shift ;;
    --keep-vnstat) KEEP_VNSTAT=1; shift ;;
    -h|--help)   sed -n '2,27p' "$0" 2>/dev/null || true; exit 0 ;;
    *) die "未知参数：$1（可用：--offset --iface --reset --save-interval --no-save-interval --uninstall --keep-vnstat）" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "请用 root 运行（命令前面有 sudo）"

# --------------------------------------------------------------------------
# 环境探测
# --------------------------------------------------------------------------
PKG=""
if command -v apt-get >/dev/null 2>&1; then PKG=apt
elif command -v apk >/dev/null 2>&1; then PKG=apk
elif command -v dnf >/dev/null 2>&1; then PKG=dnf
elif command -v yum >/dev/null 2>&1; then PKG=yum
fi

pkg_install() {
  case "$PKG" in
    apt) DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$@" >/dev/null 2>&1 ;;
    apk) apk add --no-cache "$@" >/dev/null 2>&1 ;;
    dnf) dnf install -y -q "$@" >/dev/null 2>&1 ;;
    yum) yum install -y -q "$@" >/dev/null 2>&1 ;;
    *) return 1 ;;
  esac
}

# 卸载用：apt 走 purge，连 /etc/vnstat.conf 一起清掉，不留残渣
pkg_remove() {
  case "$PKG" in
    apt) DEBIAN_FRONTEND=noninteractive apt-get purge -y -q "$@" >/dev/null 2>&1 ;;
    apk) apk del "$@" >/dev/null 2>&1 ;;
    dnf) dnf remove -y -q "$@" >/dev/null 2>&1 ;;
    yum) yum remove -y -q "$@" >/dev/null 2>&1 ;;
    *) return 1 ;;
  esac
}

# 三种调度环境：systemd / OpenRC（Alpine）/ 只有 cron
INIT=none
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  INIT=systemd
elif command -v rc-service >/dev/null 2>&1; then
  INIT=openrc
elif command -v crond >/dev/null 2>&1 || [ -x /usr/sbin/crond ] || [ -d /etc/cron.d ]; then
  INIT=cron
fi
# vnstat 的服务名在 Debian 是 vnstat，在 Alpine 是 vnstatd，按实际存在的挑
vnstat_service() {
  for name in vnstat vnstatd; do
    if [ -f "/etc/init.d/$name" ]; then echo "$name"; return 0; fi
    if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files "$name.service" >/dev/null 2>&1; then
      echo "$name"; return 0
    fi
  done
  echo vnstat
}

# --------------------------------------------------------------------------
# 卸载
# --------------------------------------------------------------------------
cron_remove() {
  for file in /etc/cron.d/cdt-probe /etc/crontabs/root /var/spool/cron/root /var/spool/cron/crontabs/root; do
    [ -f "$file" ] || continue
    grep -v "cdt-probe" "$file" > "$file.cdt-tmp" 2>/dev/null || : > "$file.cdt-tmp"
    cat "$file.cdt-tmp" > "$file" 2>/dev/null || true
    rm -f "$file.cdt-tmp"
  done
}

if [ "$DO_UNINSTALL" -eq 1 ]; then
  case "$INIT" in
    systemd)
      systemctl disable --now "$SERVICE.timer" >/dev/null 2>&1 || true
      systemctl disable --now "$SERVICE.service" >/dev/null 2>&1 || true
      rm -f "/etc/systemd/system/$SERVICE.service" "/etc/systemd/system/$SERVICE.timer"
      systemctl daemon-reload >/dev/null 2>&1 || true
      ;;
    *)
      cron_remove
      ;;
  esac
  # 先回面板销号：脚本手里还有令牌，顺手清掉面板那边的读数与令牌，
  # 省得人再回去点一次「停用探针」；连不上就提示手动处理，不中断卸载。
  if [ -f "$STATE_DIR/token" ] && [ -f "$STATE_DIR/base" ]; then
    UCODE="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 -X POST \
      -H "Authorization: Bearer $(cat "$STATE_DIR/token")" \
      "$(cat "$STATE_DIR/base")/api/v1/probe/uninstall" 2>/dev/null)" || UCODE=000
    case "$UCODE" in
      200) ok "面板记录已清除（令牌同时失效）" ;;
      *)   warn "面板记录没清掉（HTTP $UCODE），请回面板点「停用探针」" ;;
    esac
  fi

  rm -rf "$STATE_DIR" "$LIB_DIR" /var/lib/cdt-probe
  ok "本地账本已清空（/var/lib/cdt-probe）"

  # vnstat 是探针装进来的，卸载就一并带走；本机别处也在用就加 --keep-vnstat
  if [ "$KEEP_VNSTAT" -eq 1 ]; then
    log "按 --keep-vnstat 要求，保留 vnstat"
    # 安装时把 SaveInterval 调过 1 分钟，保留 vnstat 就把原配置还回去
    if [ -f "$VNCONF_BAK" ] && [ -f "$VNCONF" ]; then
      cat "$VNCONF_BAK" > "$VNCONF" && rm -f "$VNCONF_BAK" \
        && ok "vnstat 配置已还原（SaveInterval 恢复原值）"
      case "$INIT" in
        systemd) systemctl restart "$(vnstat_service)" >/dev/null 2>&1 || true ;;
        openrc)  rc-service "$(vnstat_service)" restart >/dev/null 2>&1 || true ;;
        *)       service "$(vnstat_service)" restart >/dev/null 2>&1 || true ;;
      esac
    fi
  elif command -v vnstat >/dev/null 2>&1; then
    VSVC="$(vnstat_service)"
    case "$INIT" in
      systemd) systemctl disable --now "$VSVC" >/dev/null 2>&1 || true ;;
      openrc)  rc-service "$VSVC" stop >/dev/null 2>&1 || true ;;
      *)       service "$VSVC" stop >/dev/null 2>&1 || true ;;
    esac
    if [ -n "$PKG" ] && pkg_remove vnstat; then
      ok "vnstat 已卸载"
    else
      warn "vnstat 卸载失败，请手动执行：apt purge vnstat（或 apk del / dnf remove）"
    fi
    rm -rf /var/lib/vnstat /var/lib/vnstat5 /var/lib/vnstat6
    # 我们改配置前留的备份也一起清掉（purge 只删它自己的 /etc/vnstat.conf）
    rm -f "$VNCONF_BAK"
  fi
  ok "探针已卸载"
  exit 0
fi

[ -n "$CDT_BASE" ] || die "面板地址为空，请回面板重新复制命令"
[ -n "$CDT_TOKEN" ] || die "令牌为空，请回面板重新复制命令"
if [ "$INIT" = none ]; then
  die "既没有 systemd 也没有 cron，无法安排定时上报"
fi

# --------------------------------------------------------------------------
# 依赖：vnstat + curl + jq
# --------------------------------------------------------------------------
need=""
command -v vnstat >/dev/null 2>&1 || need="$need vnstat"
command -v curl   >/dev/null 2>&1 || need="$need curl"
command -v jq     >/dev/null 2>&1 || need="$need jq"
if [ -n "$need" ]; then
  [ -n "$PKG" ] || die "缺少$need，且找不到包管理器，请手动安装"
  log "安装$need…"
  if [ "$PKG" = apt ]; then apt-get update -q >/dev/null 2>&1 || true; fi
  pkg_install $need || die "安装$need 失败"
fi
ok "vnstat $(vnstat --version 2>/dev/null | head -1 | awk '{print $2}')"

# vnstat 的开机自启比什么都重要：只 start 不 enable 的话，重启后它不再累计，
# 探针会一直上报同一个冻结值，看着在跑其实早就瞎了。
VSVC="$(vnstat_service)"
case "$INIT" in
  systemd)
    systemctl enable --now "$VSVC" >/dev/null 2>&1 || warn "vnstat 服务启动失败，稍后手动确认"
    ;;
  openrc)
    rc-update add "$VSVC" default >/dev/null 2>&1 || true
    rc-service "$VSVC" start >/dev/null 2>&1 || warn "vnstat 服务启动失败，稍后手动确认"
    ;;
  cron)
    service "$VSVC" start >/dev/null 2>&1 || warn "vnstat 服务启动失败，稍后手动确认"
    ;;
esac
ok "vnstat 服务已就绪（$VSVC）"

# vnstat 2.x 把「落库」交给 vnstatd 守护进程（SaveInterval 默认 5 分钟），命令行
# 的 --update / -u 在 2.x 上已经被移除 —— 之前这里写 `vnstat --update || vnstat -u`，
# 在 2.13 上两个都必然报「不支持」，被 || true 吞掉，等于什么也没做。
# 所以这里不「催」，只确认守护进程真的活着：它没跑，库会永远停在建库那一刻，
# 探针就只能一直报修正值，看着有数其实是死的。
vnstat_daemon_ok() {
  # 优先看进程名：vnstat 2.x 的守护进程就叫 vnstatd，与 service 名可能不同
  if command -v pgrep >/dev/null 2>&1; then
    pgrep -x vnstatd >/dev/null 2>&1 && return 0
  fi
  case "$INIT" in
    systemd) systemctl is-active --quiet "$VSVC" >/dev/null 2>&1 ;;
    openrc)  rc-service "$VSVC" status >/dev/null 2>&1 ;;
    *)       return 0 ;;  # 其他 init 判不准，别误报成故障
  esac
}

if ! vnstat_daemon_ok; then
  case "$INIT" in
    systemd) systemctl restart "$VSVC" >/dev/null 2>&1 || true ;;
    openrc)  rc-service "$VSVC" restart >/dev/null 2>&1 || true ;;
    *)       service "$VSVC" restart >/dev/null 2>&1 || true ;;
  esac
  sleep 2
fi
if vnstat_daemon_ok; then
  log "vnstatd 正在运行"
else
  warn "vnstatd 没在运行，vnstat 不会累计（先手动 systemctl restart $VSVC 看看）"
fi

# --------------------------------------------------------------------------
# 落库间隔（SaveInterval）
# --------------------------------------------------------------------------
# 面板读的是 vnstat 的数据库，不是网卡计数器，所以「多久落一次盘」直接等于探针的
# 滞后。发行版默认 SaveInterval 5（分钟），这里压到 1 分钟，滞后从 ≤5 分钟降到 ≤1 分钟，
# 代价只是每分钟多写一次几百字节的 SQLite。
#
# UpdateInterval 不动：它管的是内存里累加计数器差值，计数器本身是累计值，
# 改成 5 秒还是 20 秒，月度总量一个字节都不差。
#
# 只改这一个键，改之前备份；--keep-vnstat 卸载时按备份还原。
restart_vnstat() {
  case "$INIT" in
    systemd) systemctl restart "$VSVC" >/dev/null 2>&1 ;;
    openrc)  rc-service "$VSVC" restart >/dev/null 2>&1 ;;
    *)       service "$VSVC" restart >/dev/null 2>&1 ;;
  esac
}

apply_save_interval() {
  want="$1"
  if [ ! -f "$VNCONF" ]; then
    warn "没找到 $VNCONF，跳过 SaveInterval 调整（探针会滞后 5 分钟）"
    return 0
  fi
  cur="$(sed -n 's/^[[:space:]]*SaveInterval[[:space:]][[:space:]]*\([0-9][0-9]*\).*/\1/p' "$VNCONF" | tail -1)"
  [ -n "$cur" ] || cur=5
  if [ "$cur" = "$want" ]; then
    log "SaveInterval 已经是 ${want} 分钟，不用改"
    return 0
  fi
  # 备份只做一次：重复安装时别拿「已经改成 1 的配置」覆盖掉原始配置
  [ -f "$VNCONF_BAK" ] || cp -a "$VNCONF" "$VNCONF_BAK" 2>/dev/null || true
  # 注释行（;SaveInterval 5 或 #SaveInterval 5）也算命中：统一换成唯一一行有效配置，
  # 避免出现两行同名键，vnstat 取哪个完全看运气。
  if awk -v want="$want" '
    /^[[:space:]]*[;#]?[[:space:]]*SaveInterval[[:space:]]/ {
      if (!done) { print "SaveInterval " want; done = 1 }
      next
    }
    { print }
    END { if (!done) print "SaveInterval " want }
  ' "$VNCONF" > "$VNCONF.cdt-tmp" 2>/dev/null; then
    cat "$VNCONF.cdt-tmp" > "$VNCONF"   # 覆盖写回，保留原 inode 与权限
    rm -f "$VNCONF.cdt-tmp"
    restart_vnstat || warn "vnstat 重启失败，新间隔要等下次重启才生效"
    ok "SaveInterval：${cur} → ${want} 分钟（原配置备份在 $VNCONF_BAK）"
  else
    rm -f "$VNCONF.cdt-tmp"
    warn "改写 $VNCONF 失败，SaveInterval 保持 ${cur} 分钟"
  fi
}

if [ "$SAVE_INTERVAL" -gt 0 ]; then
  apply_save_interval "$SAVE_INTERVAL"
  INTERVAL_TXT="${SAVE_INTERVAL} 分钟"
else
  log "按 --no-save-interval 要求，不动 vnstat 配置（落库间隔保持 ${VNCONF##*/} 里的值）"
  INTERVAL_TXT="5 分钟（默认值，未修改）"
fi
log "落库间隔 ${INTERVAL_TXT}：首次上报最多等这么久就有本月读数"

# --------------------------------------------------------------------------
# 网卡
# --------------------------------------------------------------------------
pick_ifaces() {
  if [ -n "$IFACE_ARG" ]; then
    echo "$IFACE_ARG" | tr ',' ' '
    return
  fi
  # 默认出口网卡最准。busybox 的 ip 与 iproute2 都支持 route get，
  # 拿不到再退回 /proc/net/route（Alpine 上不一定装了 iproute2）。
  dev=""
  if command -v ip >/dev/null 2>&1; then
    dev="$(ip route get 1.1.1.1 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -1)"
  fi
  if [ -z "$dev" ] && [ -f /proc/net/route ]; then
    dev="$(awk '$2=="00000000" {print $1; exit}' /proc/net/route)"
  fi
  if [ -n "$dev" ]; then echo "$dev"; return; fi
  for path in /sys/class/net/*; do
    name="$(basename "$path")"
    case "$name" in
      lo|docker*|veth*|br-*|virbr*|tailscale*|tun*|tap*|wg*) continue ;;
    esac
    echo "$name"
  done
}

IFACES="$(pick_ifaces)"
[ -n "$(echo $IFACES | tr -d ' \n')" ] || die "识别不到网卡，请用 --iface 手动指定"
# 多网卡时 pick_ifaces 逐行输出，这里统一折成一行 CSV
IFACES="$(echo $IFACES)"
IFACE_CSV="$(echo "$IFACES" | tr ' ' ',')"
ok "统计网卡：$IFACE_CSV"

# --------------------------------------------------------------------------
# 拉配置（顺带验证令牌和面板可达性）
# --------------------------------------------------------------------------
cfg="$(curl -fsS --max-time 20 -H "Authorization: Bearer $CDT_TOKEN" \
        "$CDT_BASE/api/v1/probe/config" 2>/dev/null)" \
  || die "连不上面板或令牌无效：$CDT_BASE（反代要放行 /api/v1/probe/）"

cfg_get() {
  printf '%s' "$cfg" | jq -r --arg k "$1" '.[$k] // ""' 2>/dev/null
}

LABEL="$(cfg_get label)"
POOL="$(cfg_get pool)"
QUOTA="$(cfg_get quota_gb)"
MODE_LABEL="$(cfg_get net_mode_label)"
INTERVAL="$(cfg_get interval)"
[ -n "$INTERVAL" ] || INTERVAL=60
[ -n "$QUOTA" ] || QUOTA=0

if [ "$POOL" = "china" ]; then POOL_CN="国内池"; else POOL_CN="海外池"; fi
log "实例：${LABEL:-未知}（$(cfg_get region_id)，${POOL_CN} ${QUOTA} GB/月）"
log "口径：${MODE_LABEL}"

# --------------------------------------------------------------------------
# 本月已用量修正（可选，只在安装这一刻问）
# --------------------------------------------------------------------------
# 不放在面板的实例设置里：那里的值会被存下来，下个月还挂着一个上个月的数，
# 很容易忘。安装时问一次，用一次就够。
ask_offset() {
  # curl | sh 时 stdin 是脚本本体，直接 read 会把后面的脚本文本读走，所以优先 /dev/tty；
  # 把脚本存成文件再 sh 的时候 stdin 就是终端，退回 stdin 也能问。
  #
  # 两个坑，都会让整个安装静默中断（后面的落盘、装 timer 全不执行）：
  #   1. 不能用 `exec 3</dev/tty` 探测：打不开时 dash/ash 直接把脚本退出，
  #      而且错误已被重定向掉，用户只看到命令「跑完了」。
  #   2. fd 不能只读打开：`exec 3</dev/tty` 是只读的，随后 printf 写不进去，
  #      set -e 一样会把脚本带走。所以下面每次读写都用 `<>` 现开现关。
  if [ -c /dev/tty ] && ( : <>/dev/tty ) 2>/dev/null; then
    TTY=/dev/tty
  elif [ -t 0 ]; then
    TTY=stdin
  else
    warn "没有可用的交互终端，跳过修正值（要填就重跑并加 --offset 12.5）"
    return 0
  fi

  say() {
    if [ "$TTY" = stdin ]; then printf '%s\n' "$*"; else printf '%s\n' "$*" >"$TTY"; fi
  }
  ask() {
    if [ "$TTY" = stdin ]; then
      printf '  > '
      IFS= read -r ans || ans=""
    else
      printf '  > ' >"$TTY"
      IFS= read -r ans <"$TTY" || ans=""
    fi
  }

  say ""
  say "  本机本月已用流量（GB，直接回车 = 0）"
  say "  vnstat 从这一刻才开始记账，本月之前用掉的它不知道；填进来才不会低估。"
  tries=0
  while [ "$tries" -lt 3 ]; do
    ans=""
    ask
    ans="$(printf '%s' "$ans" | tr -d ' \t\r')"
    [ -n "$ans" ] || break
    case "$ans" in
      *[!0-9.]*) warn "要填数字，单位 GB，例如 12.5"; tries=$((tries + 1)); continue ;;
    esac
    over=0
    if awk -v q="$QUOTA" 'BEGIN{exit !(q>0)}'; then
      awk -v o="$ans" -v q="$QUOTA" 'BEGIN{exit !(o<=q)}' || over=1
    fi
    if [ "$over" -eq 1 ]; then
      warn "${ans} GB 超过配额 ${QUOTA} GB，填本机本月已用量"
      tries=$((tries + 1))
      continue
    fi
    OFFSET="$ans"
    break
  done
}

if [ "$OFFSET_SET" -eq 0 ]; then
  KEPT=""
  if [ "$DO_RESET" -eq 0 ] && [ -f "$STATE_FILE" ]; then
    # 本月已经填过就沿用，重装时不再追问第二遍
    KEPT="$(jq -r --arg m "$(TZ=Asia/Shanghai date +%Y-%m)" \
      'if .offset_month==$m and (.offset_gb // 0) > 0 then (.offset_gb | tostring) else "" end' \
      "$STATE_FILE" 2>/dev/null || true)"
  fi
  if [ -n "$KEPT" ]; then
    OFFSET="$KEPT"
    ok "沿用本月已填的修正值：${OFFSET} GB"
  else
    # 交互失败（终端被抢、写不进去）也只是拿不到修正值，绝不能中断安装
    ask_offset || true
  fi
fi

# 修正值必须是数字，且不能超过配额：单机用量不可能超过整包额度，超了就是填错了。
# 两件事分开校验 —— 混在一起报「超过配额」会把人带偏。
case "$OFFSET" in
  ''|*[!0-9.]*) die "修正值必须是数字（单位 GB），当前：$OFFSET" ;;
esac
if ! awk -v o="$OFFSET" -v q="$QUOTA" 'BEGIN{exit !(o<=q)}'; then
  die "修正值 ${OFFSET} GB 超过配额 ${QUOTA} GB，请填本机当月已用量"
fi

# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------
mkdir -p "$STATE_DIR" "$LIB_DIR" "$(dirname "$STATE_FILE")"
chmod 700 "$STATE_DIR"
umask 077
printf '%s' "$CDT_TOKEN" > "$STATE_DIR/token"
printf '%s' "$CDT_BASE"  > "$STATE_DIR/base"
printf '%s' "$IFACE_CSV" > "$STATE_DIR/iface"
chmod 600 "$STATE_DIR/token" "$STATE_DIR/base" "$STATE_DIR/iface"
ok "令牌已写入 $STATE_DIR/token（0600）"

if [ "$DO_RESET" -eq 1 ]; then
  rm -f "$STATE_FILE"
  ok "本地账本已清空"
fi

if [ ! -f "$STATE_FILE" ]; then
  # CDT 免费额度按北京时间自然月重置，账本也跟着北京时间翻月，
  # 与面板的显示时区无关（面板时区是用户可改的）。
  MONTH="$(TZ=Asia/Shanghai date +%Y-%m)"
  jq -n --arg m "$MONTH" --argjson o "$OFFSET" \
    '{month:$m, peak_gb:0, offset_gb:$o, offset_month:$m, peak_at:0}' > "$STATE_FILE"
elif awk -v o="$OFFSET" 'BEGIN{exit !(o>0)}'; then
  # 账本已存在（重装、或改了 --offset 重跑）：本月修正值要写回去，
  # 否则 report.sh 读到的还是上一次的值。跨月也照写 —— peak 由 report.sh
  # 按月份自己归零，offset 跟 offset_month 走，这里只需要把月份改成当月。
  MONTH="$(TZ=Asia/Shanghai date +%Y-%m)"
  tmp_state="$(mktemp)"
  if jq --arg m "$MONTH" --argjson o "$OFFSET" \
      '.offset_gb=$o | .offset_month=$m' "$STATE_FILE" > "$tmp_state" 2>/dev/null; then
    mv "$tmp_state" "$STATE_FILE"
  else
    rm -f "$tmp_state"
  fi
fi
if awk -v o="$OFFSET" 'BEGIN{exit !(o>0)}'; then
  ok "本月已用修正：${OFFSET} GB（只在本月生效，跨月自动失效）"
fi

# --------------------------------------------------------------------------
# 上报脚本（POSIX sh + jq，Alpine 的 busybox 也能跑）
# --------------------------------------------------------------------------
cat > "$LIB_DIR/report.sh" <<'SH'
#!/bin/sh
# 把 vnstat 的本月读数上报给面板。由面板下发的安装脚本写入，不要手改。
#
# 三条容易出错的地方，这里都按最保守的方式处理：
# 1. 单位：vnstat 2.x 的 --json 是**字节**（1.x 才是 KiB），按根节点的
#    jsonversion 区分：2 原样用，1 乘 1024。这里踩过坑 —— 2.x 上又乘了
#    1024，读数大 1024 倍，护栏直接丢弃，探针等于白装。
# 2. 记账起点：vnstat 从安装那一刻才开始累计，当月之前的量它不知道。所以本地
#    记一本 peak 账本：读数只增不减，库被删 / 重装后也不会掉回 0。
# 3. 月份：按北京时间翻月。面板会校验上报的月份，对不上整条丢弃 ——
#    宁可少一次上报，也不要用上个月的数去判这个月的保护。

set -eu

STATE_DIR=/etc/cdt-probe
STATE_FILE=/var/lib/cdt-probe/state.json

read_file() { [ -f "$1" ] && cat "$1" || echo ""; }

BASE="$(read_file "$STATE_DIR/base")"
TOKEN="$(read_file "$STATE_DIR/token")"
IFACES="$(read_file "$STATE_DIR/iface" | tr ',' ' ')"
[ -n "$BASE" ] && [ -n "$TOKEN" ] || { echo "探针未配置（缺 base/token），跳过" >&2; exit 1; }
[ -n "$(echo "$IFACES" | tr -d ' ')" ] || { echo "没有网卡可统计，跳过" >&2; exit 1; }

MONTH="$(TZ=Asia/Shanghai date +%Y-%m)"
RX=0
TX=0
SEEN=0

for iface in $IFACES; do
  raw="$(vnstat --json -i "$iface" 2>/dev/null || true)"
  [ -n "$raw" ] || continue
  pair="$(printf '%s' "$raw" | jq -r '
    (if ((.jsonversion // "2") | tostring) == "1" then 1024 else 1 end) as $mul
    | (.interfaces // .interface // []) as $ifs
    | (if ($ifs | length) > 0
       then [ $ifs[] | (.traffic.month // [])[] ]
       else ((.traffic.month // .traffic.months) // [])
       end) as $m
    | if ($m | length) == 0 then empty
      else ($m | last | "\(((.rx // 0) * $mul) | floor) \(((.tx // 0) * $mul) | floor)") end
  ' 2>/dev/null || true)"
  [ -n "$pair" ] || continue
  r="$(echo "$pair" | awk '{print $1}')"
  t="$(echo "$pair" | awk '{print $2}')"
  RX=$((RX + r))
  TX=$((TX + t))
  SEEN=$((SEEN + 1))
done

# 账本：同月才沿用，跨月自动归零。要在下面判断「有没有数据」之前读出来 ——
# 刚装好那会儿 vnstat 还是空的，能不能先按修正值报一次，取决于本月报过没有。
if [ -f "$STATE_FILE" ]; then
  PEAK="$(jq -r --arg m "$MONTH" 'if .month==$m then (.peak_gb // 0) else 0 end' "$STATE_FILE" 2>/dev/null || echo 0)"
  OFFSET="$(jq -r --arg m "$MONTH" 'if .offset_month==$m then (.offset_gb // 0) else 0 end' "$STATE_FILE" 2>/dev/null || echo 0)"
else
  PEAK=0
  OFFSET=0
fi
[ -n "$PEAK" ] || PEAK=0
[ -n "$OFFSET" ] || OFFSET=0

if [ "$SEEN" -eq 0 ]; then
  # vnstat 还没攒够第一个统计周期（刚装好最多等一个 5 分钟周期）。分两种情况：
  # 1. 本月还没成功上报过、且有修正值 —— 修正值本身就是一份有效读数
  #    （vnstat 累计 0，本月已用 = 修正值），先报上去，面板立刻能看到探针活着，
  #    不用干等 5 分钟；
  # 2. 之前已经报过 —— 没数据只能是 vnstat 挂了或库被清，这时候报修正值等于
  #    谎报「用量没涨」，直接跳过，5 分钟后面板自动回退纯 API。
  if [ "$PEAK" = "0" ] && awk -v o="$OFFSET" 'BEGIN{exit !(o>0)}'; then
    echo "vnstat 还没攒到本月数据，先按修正值 ${OFFSET} GB 上报（累计从 0 起算）" >&2
  else
    echo "vnstat 暂时没有本月数据，跳过本次上报" >&2
    exit 2
  fi
fi

BODY="$(jq -n \
  --arg iface "$(echo $IFACES | tr ' ' ',')" \
  --argjson rx "$RX" --argjson tx "$TX" \
  --argjson offset "$OFFSET" --argjson peak "$PEAK" \
  --arg month "$MONTH" \
  '{iface:$iface, rx:$rx, tx:$tx, offset_gb:$offset, peak_gb:$peak, month:$month, vnstat_ok:true}')"

# 不用 -f：4xx/5xx 也要把响应体读回来，否则「令牌失效」和「网络不通」
# 在日志里长得一模一样，排查时只能靠猜。
TMP="$(mktemp)"
CODE="$(printf '%s' "$BODY" | curl -sS --max-time 25 -o "$TMP" -w '%{http_code}' -X POST \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "User-Agent: CDT-Probe/__CDT_VERSION__" \
  --data-binary @- "$BASE/api/v1/probe/report" 2>/dev/null)" || CODE=000
RESP="$(cat "$TMP" 2>/dev/null || echo "")"
rm -f "$TMP"
if [ "$CODE" != "200" ]; then
  # 上报失败不写账本：账本只记「已经确认过的读数」，否则面板挂了几天，
  # 恢复后账本记着一堆没送出去的值，取大时反而抬高判定。
  echo "上报失败：HTTP $CODE ${RESP}" >&2
  exit 1
fi

# 限速要在「成功」之前判：面板回的是 ok=true + throttled=true，读数是真的
# 但没写库。单列一个退出码，调用方就不会把「跳过」打成「成功」。
if [ "$(printf '%s' "$RESP" | jq -r '.throttled // false')" = "true" ]; then
  echo "距上次上报太近，本次跳过（读数未变，不是失败）" >&2
  exit 3
fi

OK="$(printf '%s' "$RESP" | jq -r '.ok // false' 2>/dev/null || echo false)"
if [ "$OK" = "true" ]; then
  # 账本记的是**不含修正值**的那份（base_gb）：服务端已经把单位折算和计费口径
  # （出方向 / 出入取大）算好了，本地再算一遍只会出现两套数字；记含修正的值
  # 则会在下月 offset 归零时凭空掉下去。
  NEWBASE="$(printf '%s' "$RESP" | jq -r '.base_gb // 0')"
  NEWPEAK="$(awk -v a="$PEAK" -v b="$NEWBASE" 'BEGIN{print (b>a?b:a)}')"
  jq -n --arg m "$MONTH" --argjson p "$NEWPEAK" --argjson o "$OFFSET" \
    --arg om "$([ "$(awk -v o="$OFFSET" 'BEGIN{print (o>0?1:0)}')" = "1" ] && echo "$MONTH" || echo "")" \
    --argjson t "$(date +%s)" \
    '{month:$m, peak_gb:$p, offset_gb:$o, offset_month:$om, peak_at:$t}' > "$STATE_FILE"
  echo "探针 $(printf '%s' "$RESP" | jq -r '.probe_gb') GB · API $(printf '%s' "$RESP" | jq -r '.api_gb') GB · 判定 $(printf '%s' "$RESP" | jq -r '.used_gb') GB"
  exit 0
fi

echo "面板未接受本次上报：$(printf '%s' "$RESP" | jq -r '.reason // "未知"')" >&2
exit 1
SH
chmod 755 "$LIB_DIR/report.sh"

# --------------------------------------------------------------------------
# 定时任务
# --------------------------------------------------------------------------
case "$INIT" in
  systemd)
    cat > "/etc/systemd/system/$SERVICE.service" <<EOF
[Unit]
Description=CDT-Management traffic probe (vnstat)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
Environment=CDT_PROBE_VERSION=$CDT_VERSION
ExecStart=/bin/sh $LIB_DIR/report.sh
# 面板临时不可达时不要把这次失败拖成高频重试，等下一个周期就好
TimeoutStartSec=90
EOF
    cat > "/etc/systemd/system/$SERVICE.timer" <<EOF
[Unit]
Description=CDT-Management traffic probe timer

[Timer]
OnBootSec=2min
OnUnitActiveSec=${INTERVAL}s
AccuracySec=30s
Unit=$SERVICE.service

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload >/dev/null 2>&1
    systemctl enable --now "$SERVICE.timer" >/dev/null 2>&1 || die "定时器启动失败"
    ok "每 ${INTERVAL} 秒上报一次（systemd timer）"
    ;;
  *)
    MIN=$((INTERVAL / 60))
    [ "$MIN" -ge 1 ] || MIN=1
    LINE="*/$MIN * * * * /bin/sh $LIB_DIR/report.sh >/dev/null 2>&1 $CRON_TAG"
    cron_remove
    if [ -d /etc/cron.d ]; then
      printf 'SHELL=/bin/sh\n%s\n' "$LINE" > /etc/cron.d/cdt-probe
      chmod 644 /etc/cron.d/cdt-probe
    else
      # Alpine / busybox：crond 读 /etc/crontabs/root
      mkdir -p /etc/crontabs
      printf '%s\n' "$LINE" >> /etc/crontabs/root
      chmod 600 /etc/crontabs/root
    fi
    # crond 没跑的话定时任务等于没装，这里顺手拉起来并设成开机自启
    if [ "$INIT" = openrc ]; then
      rc-update add crond default >/dev/null 2>&1 || true
      rc-service crond start >/dev/null 2>&1 || true
    elif command -v crond >/dev/null 2>&1; then
      crond >/dev/null 2>&1 || true
    fi
    ok "每 ${MIN} 分钟上报一次（cron）"
    ;;
esac

# --------------------------------------------------------------------------
# 首次上报 + 自检
# --------------------------------------------------------------------------
echo
log "首次上报…"
RC=0
if /bin/sh "$LIB_DIR/report.sh"; then RC=0; else RC=$?; fi
# 三种「没报成」要分开说：攒数据中、被面板限速、真失败。
# 以前一律打「✓ 上报成功」，跟上面的「跳过本次上报」自相矛盾。
case "$RC" in
  0) ok "上报成功" ;;
  2) warn "vnstat 还没攒到本月数据，本次未上报；落库间隔 ${INTERVAL_TXT}，稍后自动补上" ;;
  3) log "面板刚收过同样的读数，本次跳过（正常）" ;;
  *) warn "首次上报未成功，看日志：journalctl -u $SERVICE -n 30（systemd）/ logread（Alpine）" ;;
esac

echo
echo "  ── 当前状态 ──"
log "实例：${LABEL:-未知}（${POOL_CN}，配额 ${QUOTA} GB）"
log "网卡：$IFACE_CSV"
log "口径：${MODE_LABEL}"
if command -v vnstat >/dev/null 2>&1; then
  SHOWN=0
  for iface in $IFACES; do
    out="$(vnstat -i "$iface" -m 2>&1 || true)"
    case "$out" in
      *"No data"*|*"no data"*|*"not enough data"*)
        # 刚装好还没到第一个落库周期时库是空的（周期见 SaveInterval，安装时已压到 1 分钟）。
        # 直接把 vnstat 那句英文原文打出来只会让人以为装坏了。
        log "vnstat -m（$iface）：暂无本月数据（落库间隔 ${INTERVAL_TXT}，稍后自动出现）"
        ;;
      *)
        # 只认「2026-12 …」这种月份行。原来用 tail -3 | head -1，vnstat 末尾
        # 多一行空行或 estimated 行就会把分隔线当成数据打出来。
        line="$(printf '%s\n' "$out" | awk '
          /^[[:space:]]*[0-9][0-9][0-9][0-9]-[0-9][0-9]/ { sub(/^[[:space:]]+/, ""); l = $0 }
          END { if (l != "") print l }
        ')"
        if [ -n "$line" ]; then
          log "vnstat -m（$iface）：$line"
          SHOWN=1
        fi
        ;;
    esac
  done
  if [ "$SHOWN" -eq 1 ]; then
    log "上面这行是 vnstat 自己报的数，和面板上显示的对一下：差三个数量级就是单位算错了"
  fi
fi
log "账本：$STATE_FILE"
echo
echo "  探针已就绪。面板上那条实例的流量会开始显示「API / vnstat」两个数，"
echo "  判定值取两者较大的那个；vnstat 超过 5 分钟没上报就自动回退到纯 API。"
