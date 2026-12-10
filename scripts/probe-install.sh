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
#     sh -s -- --offset 12.5      本月计费流量（GB，按面板口径：弹性公网 IP 填出站，
#                                 共享带宽填出入取大那个）；不填时安装过程会问一次
#     sh -s -- --iface eth0,eth1  手动指定网卡，默认自动识别
#     sh -s -- --reset            清掉本地账本重新累计
#     sh -s -- --save-interval 1  把 vnstat 落库间隔调成 N 分钟（默认 1，0 = 不改）
#     sh -s -- --no-save-interval 不动 vnstat 配置，保持发行版默认的 5 分钟
#     sh -s -- --uninstall        卸载探针：停定时任务、删本地账本、回面板销号，
#                                 vnstat 与它的数据库一起卸掉（装探针之前就有 vnstat
#                                 的机器会自动保留，不动别人在用的监控）
#     sh -s -- --keep-vnstat      卸载时保留 vnstat，并按备份还原它的配置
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
# 本次填进来的 OFFSET 是「本月已用量」（面板口径）还是已经折好的差额：
# 口径值（命令行 --offset、交互输入）= 1，落盘前要扣掉 vnstat 已记的部分；
# 直接回车保留旧值 = 0，账本里本来就是差额，不能再扣一次。
OFFSET_IS_TOTAL=0
IFACE_ARG=""
DO_RESET=0
DO_UNINSTALL=0
KEEP_VNSTAT=0
# 默认把 vnstat 的落库间隔从 5 分钟压到 1 分钟：面板读的是数据库，
# 不落盘就一直看不到新读数。0 = 不动用户配置。
SAVE_INTERVAL=1
# 交互等待上限（秒）。终端在、输入却进不来时，不能让安装停在一个提示符上：
# 超时按「回车」处理，用接口读数继续。
# stdin 是管道（curl … | sh）时只等 30 秒：新版 sudo 默认 use_pty，会把命令
# 塞进另一个 pty，键位还挂在原终端上 —— 回显看得见，脚本这边永远收不到，
# 等 120 秒只是让人对着屏幕干熬。
if [ -t 0 ]; then ASK_TIMEOUT=120; else ASK_TIMEOUT=30; fi
# `read -t` 不是 POSIX。dash（Debian / Ubuntu 的 /bin/sh）会直接报
# `sh: 927: read: Illegal option -t` 并立刻返回，等于把交互整段跳过 ——
# 2026-12-10 真机就是这么跳过「校准本月用量」的。所以先探一次能力：
# 能用才带 -t，不能用退到 timeout 命令，两者都没有才阻塞读。
READ_T=""
# set -e 下探针失败会直接把脚本带走，必须 `|| true`
_rt_err="$( (IFS= read -r -t 0 _rt </dev/null) 2>&1 )" || true
case "$_rt_err" in
  *[Ii]llegal*|*[Uu]nsupported*|*[Ii]nvalid*|*not\ supported*) : ;;
  *) READ_T="-t $ASK_TIMEOUT" ;;
esac
unset _rt_err _rt
# 连 `timeout` 都不能裸用：GNU coreutils 默认把被跑的命令塞进**新进程组**，
# 子进程再去读终端就会吃到 SIGTTIN 被挂起 —— 字照样回显，`read` 永远收不到
# 回车。2026-12-10 真机就是这样：提示符出来了、能打字、20 秒后超时。
# `--foreground` 让子进程留在当前前台进程组，才能真读终端；先探它认不认。
TIMEOUT_FG=""
if command -v timeout >/dev/null 2>&1; then
  if timeout --foreground 0 true >/dev/null 2>&1; then TIMEOUT_FG="--foreground"; fi
fi

# ---- 颜色 ----------------------------------------------------------------
# 取面板深色主题那套色：主绿 #2fbe8c、次青 #38bdf8、琥珀 #e0a13a、红 #f0707e。
# 终端只有 16 色，就近映射成 32 / 36 / 33 / 31，主色再加粗一档。
# 分配：标题粗绿、阶段行与成功绿勾绿、摘要行的标题青、警告琥珀、失败红。
# 摘要的值一律不染色 —— 染了值，整块会跳，标签反而读不出来。
# 只在真终端开色：重定向到文件/日志时纯文本，NO_COLOR / TERM=dumb 也能关。
# 用 printf 生成真实 ESC 字节，而不是把 \033 塞进变量的格式串 —— 那样
# 内容里出现 % 或 \ 会被 printf 当格式解析。
if [ -t 1 ] && [ "${TERM:-}" != "dumb" ] && [ -z "${NO_COLOR:-}" ]; then
  _esc="$(printf '\033')"
  C_R="${_esc}[0m";  C_G="${_esc}[32m"
  C_GB="${_esc}[1;32m"   # 标题：面板主绿加粗
  C_C="${_esc}[36m"      # 摘要行标题：面板次青
  C_Y="${_esc}[33m"; C_RD="${_esc}[31m"
else
  C_R=""; C_G=""; C_GB=""; C_C=""; C_Y=""; C_RD=""
fi
unset _esc

log()  { printf '  %s\n' "$*"; }
# 阶段行：进入每个会卡住的环节先打一行。卡住时最后一行就是卡点，
# 不用再让人对着空白猜是在装包、起服务还是等输入。
step() { printf '  %s· %s%s\n' "$C_G" "$*" "$C_R"; }
ok()   { printf '  %s✓%s %s\n' "$C_G" "$C_R" "$*"; }
warn() { printf '  %s!%s %s\n' "$C_Y" "$C_R" "$*" >&2; }
die()  { printf '  %s✗%s %s\n' "$C_RD" "$C_R" "$*" >&2; exit 1; }
# 字节 → GiB 两位小数。与面板同一口径（1024³），不是 1000³。
gb_of() { awk -v b="${1:-0}" 'BEGIN{printf "%.2f", b / 1073741824}'; }

while [ $# -gt 0 ]; do
  case "$1" in
    --offset)
      # 缺值时不能直接 shift 2：dash/ash 会报 shift count out of range，
      # 被 set -e 带走，屏幕上只有一句 shell 报错，用户不知道该怎么填。
      [ $# -ge 2 ] || die "--offset 需要一个数字（GB），例如 --offset 12.5"
      OFFSET="$2"; OFFSET_SET=1; OFFSET_IS_TOTAL=1; shift 2 ;;
    --offset=*)  OFFSET="${1#*=}"; OFFSET_SET=1; OFFSET_IS_TOTAL=1; shift ;;
    --iface)
      [ $# -ge 2 ] || die "--iface 需要一个网卡名，例如 --iface eth0"
      IFACE_ARG="$2"; shift 2 ;;
    --iface=*)  IFACE_ARG="${1#*=}"; shift ;;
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
    -h|--help)   sed -n '2,29p' "$0" 2>/dev/null || true; exit 0 ;;
    *) die "未知参数：$1（可用：--offset --iface --reset --save-interval --no-save-interval --uninstall --keep-vnstat）" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "请用 root 运行（命令前面有 sudo）"

# CDT 免费额度按北京时间自然月重置，账本也跟着北京时间翻月。
# Alpine 基础镜像不带 tzdata，TZ=Asia/Shanghai 找不到 zoneinfo 时 musl 会
# 静默按 UTC 算 —— 月初那 8 小时就会把月份记成上个月，面板校验不过直接丢上报。
# 退路用 POSIX TZ 串 UTC-8（等价 UTC+8，musl/busybox 都认，不依赖 zoneinfo）。
month_bj() {
  if [ -f /usr/share/zoneinfo/Asia/Shanghai ]; then
    TZ=Asia/Shanghai date +%Y-%m
  else
    TZ=UTC-8 date +%Y-%m
  fi
}

# --------------------------------------------------------------------------
# 环境探测
# --------------------------------------------------------------------------
PKG=""
if command -v apt-get >/dev/null 2>&1; then PKG=apt
elif command -v apk >/dev/null 2>&1; then PKG=apk
elif command -v dnf >/dev/null 2>&1; then PKG=dnf
elif command -v yum >/dev/null 2>&1; then PKG=yum
fi

# vnstat 是不是这台机器上本来就有的：卸载时只删探针自己装的那个，
# 免得把用户另作他用的监控连根拔掉（老版本装的探针没有这条记录，见落盘段）。
VNSTAT_PREEXIST=0
if command -v vnstat >/dev/null 2>&1; then VNSTAT_PREEXIST=1; fi

pkg_install() {
  case "$PKG" in
    apt) DEBIAN_FRONTEND=noninteractive apt-get install -y -q \
           -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 -o Acquire::Retries=1 \
           "$@" >/dev/null 2>&1 ;;
    apk) apk_run "$APK_LOCAL_WAIT" "$@" >/dev/null 2>&1 ;;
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

# --------------------------------------------------------------------------
# Alpine 兜底源：精简系统常常没有可用的软件库
# --------------------------------------------------------------------------
# 常见三种：/etc/apk/repositories 是空的、只留了 main（vnstat 在 community）、
# 或者指向的内网镜像里根本没有这个包。这时不去改用户那份 repositories，
# 直接用命令行指定 Alpine 官方 CDN 的 main + community，apk 自己算依赖、验签。
#
# 另一半问题是「卡住」：apk 的网络请求没有上限，repositories 里挂着一个连不通
# 的镜像时它会一直等，脚本这边全程静默，用户看到的就是停在「安装 vnstat…」。
# 所以 apk 的每次调用都套一层 timeout，并给整个换源过程一个总预算。
ALPINE_MIRRORS="https://mirrors.aliyun.com/alpine https://dl-cdn.alpinelinux.org/alpine"
ALPINE_CDN="https://dl-cdn.alpinelinux.org/alpine"
APK_LOCAL_WAIT=20    # 本机软件库：取索引 + 下包，慢链路十几秒也算正常，20 秒还没
                     # 回应就按「不通」处理，去试镜像
APK_WAIT=20          # 镜像单次调用的上限（秒）
APK_BUDGET=70        # 单次换源总预算（秒）：够同厂镜像 + 官方 CDN 各试一轮，
                     # 超了就不再试，直接报错给手动命令——宁可给方法，也不让人干等
APK_SRC=""           # 最终装上的源，用于结果提示
APK_TRIED=0          # 已经试过本机软件库且失败：后续子包不再重复等一遍

# 带超时的 apk add（$1 = 秒数）。极精简的 busybox 可能没把 timeout 编进去，
# 那种机器上裸调 apk 又会变成无限等待 —— 自己起个看门狗，到点直接杀。
apk_run() {
  w="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$w" apk add --no-cache "$@"
    return $?
  fi
  apk add --no-cache "$@" &
  _apk_pid=$!
  ( sleep "$w"; kill -9 "$_apk_pid" 2>/dev/null ) >/dev/null 2>&1 &
  _apk_wd=$!
  _apk_rc=0
  wait "$_apk_pid" || _apk_rc=$?
  kill "$_apk_wd" 2>/dev/null || true
  return "$_apk_rc"
}

# 提示里的域名，去掉 https:// 让一行放得下
host_of() {
  v="${1#*://}"
  echo "${v%%/*}"
}

# /etc/alpine-release 里是 3.20.3 这种，仓库目录是 v3.20；解析不出来就用 latest-stable
alpine_branch() {
  v="$(tr -d ' \t\r\n' < /etc/alpine-release 2>/dev/null || true)"
  case "$v" in
    [0-9]*.[0-9]*)
      major="${v%%.*}"
      rest="${v#*.}"
      echo "v${major}.${rest%%.*}"
      ;;
    *) echo latest-stable ;;
  esac
}

# apk 自己的架构名（x86_64 / aarch64 / armv7 / armhf / x86 …），拿不到就按 uname 映射
alpine_arch() {
  a="$(apk --print-arch 2>/dev/null || true)"
  if [ -n "$a" ]; then echo "$a"; return 0; fi
  case "$(uname -m 2>/dev/null)" in
    x86_64|amd64)  echo x86_64 ;;
    aarch64|arm64) echo aarch64 ;;
    armv7*)        echo armv7 ;;
    armv6*|armv5*) echo armhf ;;
    i?86)          echo x86 ;;
    ppc64le)       echo ppc64le ;;
    s390x)         echo s390x ;;
    riscv64)       echo riscv64 ;;
    *)             echo "" ;;
  esac
}

# 依次试：本机版本分支 → latest-stable，每个分支先试同厂镜像再试官方 CDN。
# 先按正常验签，失败才放开验签（机器上没有 alpine-keys 时必失败，而源本身走 TLS）。
apk_cdn_install() {
  [ -n "$(alpine_arch)" ] || return 1
  # 老 apk 不认 --repositories-file；认就带上，本机那份 repositories 完全忽略
  repo_iso=""
  if apk add --help 2>&1 | grep -q -- '--repositories-file'; then
    repo_iso="--repositories-file=/dev/null"
  fi
  deadline=$(( $(date +%s) + APK_BUDGET ))
  # 每次调用前都查预算：一个镜像要打两次（正常验签 + 放行验签），只在轮次
  # 之间检查的话，慢镜像能把预算吃成两倍。
  try_apk() {
    [ "$(date +%s)" -lt "$deadline" ] || return 1
    apk_run "$APK_WAIT" "$@"
  }
  # 补装子包（vnstat-openrc）时会第二次进来，APK_SRC 已有值：先只试那个源，
  # 省掉一整轮全镜像遍历 —— 总等待时间直接砍一半。
  if [ -n "$APK_SRC" ]; then
    if try_apk $repo_iso --repository "$APK_SRC/main" --repository "$APK_SRC/community" "$@" >/dev/null 2>&1 \
    || try_apk --allow-untrusted $repo_iso --repository "$APK_SRC/main" --repository "$APK_SRC/community" "$@" >/dev/null 2>&1; then
      return 0
    fi
  fi
  for b in "$(alpine_branch)" latest-stable; do
    for m in $ALPINE_MIRRORS; do
      main="$m/$b/main"
      comm="$m/$b/community"
      if try_apk $repo_iso --repository "$main" --repository "$comm" "$@" >/dev/null 2>&1 \
      || try_apk --allow-untrusted $repo_iso --repository "$main" --repository "$comm" "$@" >/dev/null 2>&1; then
        APK_SRC="$m/$b"
        return 0
      fi
      # 失败也要留痕：不写的话，用户只看到「装不上」，不知道试过哪些源
      warn "不可用：$(host_of "$m")/$b"
    done
  done
  return 1
}

# 装包：先按本机软件库装，失败再走 Alpine 官方源
install_pkgs() {
  [ $# -gt 0 ] || return 0
  # 已经确认本机源不通（APK_SRC 有值，或上一次已经试过并失败），
  # 后面补装子包就别再让它耗一遍超时
  if [ -z "$APK_SRC" ] && [ "${APK_TRIED:-0}" -eq 0 ]; then
    if pkg_install "$@"; then
      # 本机软件库一路成功时原来什么都不打，屏幕上看不出这一步到底成没成
      [ "$PKG" = apk ] && ok "已从本机软件库装上 $*"
      return 0
    fi
    [ "$PKG" = apk ] || return 1
    APK_TRIED=1
    warn "本机软件库 ${APK_LOCAL_WAIT} 秒没响应，改用镜像（${APK_WAIT} 秒/次，总预算 ${APK_BUDGET} 秒）"
  fi
  if apk_cdn_install "$@"; then
    ok "已从 $(host_of "$APK_SRC")/${APK_SRC##*/} 装上"
    return 0
  fi
  return 1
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
  step "停用定时上报"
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
    step "回面板销号（最多 15 秒）"
    UCODE="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 -X POST \
      -H "Authorization: Bearer $(cat "$STATE_DIR/token")" \
      "$(cat "$STATE_DIR/base")/api/v1/probe/uninstall" 2>/dev/null)" || UCODE=000
    case "$UCODE" in
      200) UN_PANEL="记录与令牌已清除" ;;
      *)   UN_PANEL="没清掉（HTTP $UCODE），请回面板点「停用探针」" ;;
    esac
  else
    UN_PANEL="没有本地令牌，跳过（面板上如还有记录请手动停用）"
  fi

  # vnstat 的归属要在删 STATE_DIR 之前读出来
  OWN_VNSTAT=1
  if [ -f "$STATE_DIR/own_vnstat" ]; then
    OWN_VNSTAT="$(cat "$STATE_DIR/own_vnstat" 2>/dev/null || echo 1)"
  elif [ ! -f "$STATE_DIR/token" ]; then
    # 连探针令牌都没有：这台机器没装过（或已经卸干净了），它的 vnstat 不是我们装的。
    # 默认按 1 处理会出大事 —— 卸过一次之后记录没了，再跑一次 --uninstall 就会把
    # 用户自己的 vnstat 连库一起删掉。
    OWN_VNSTAT=0
  fi
  case "$OWN_VNSTAT" in 0|1) : ;; *) OWN_VNSTAT=1 ;; esac

  step "清理账本、令牌与上报脚本"
  rm -rf "$STATE_DIR" "$LIB_DIR" /var/lib/cdt-probe

  # 安装时给 vnstatd 加的 TZ 环境变量也要撤掉 —— 保留 vnstat 的情况下更不能留，
  # 那会让别人的 vnstat 也按北京时间翻月。撤完必须重启，否则跑着的 vnstatd
  # 还带着旧环境变量，直到下次重启才恢复系统时区。
  step "撤掉给 vnstatd 加的时区设置"
  VSVC_U="$(vnstat_service 2>/dev/null || true)"
  if [ -n "$VSVC_U" ]; then
    rm -f "/etc/systemd/system/${VSVC_U}.service.d/cdt-probe-tz.conf" 2>/dev/null || true
    rmdir "/etc/systemd/system/${VSVC_U}.service.d" 2>/dev/null || true
    systemctl daemon-reload >/dev/null 2>&1 || true
    # 安装时可能写的是 Asia/Shanghai，也可能是没有 tzdata 时的 UTC-8，两种都撤
    if [ -f "/etc/conf.d/$VSVC_U" ] && grep -qE '^export TZ=(Asia/Shanghai|UTC-8)$' "/etc/conf.d/$VSVC_U" 2>/dev/null; then
      tmp_tz="$(mktemp)"
      grep -vE '^export TZ=(Asia/Shanghai|UTC-8)$' "/etc/conf.d/$VSVC_U" > "$tmp_tz" 2>/dev/null || true
      cat "$tmp_tz" > "/etc/conf.d/$VSVC_U" && rm -f "$tmp_tz"
    fi
    # 下面要删包的话这次重启是白费，但只多几毫秒；保留 vnstat 时它是必要的
    case "$INIT" in
      systemd) systemctl restart "$VSVC_U" >/dev/null 2>&1 || true ;;
      openrc)  rc-service "$VSVC_U" restart >/dev/null 2>&1 || true ;;
      *)       service "$VSVC_U" restart >/dev/null 2>&1 || true ;;
    esac
  fi

  # vnstat 是探针装进来的，卸载就一并带走；本机别处也在用就加 --keep-vnstat。
  # 安装前机器上就有 vnstat 的（own_vnstat=0）默认保留 —— 那不是我们的东西，
  # 连库一起删会把别人几个月的监控数据抹掉。
  KEEP_VN=0
  UN_VN="未安装（跳过）"
  if [ "$KEEP_VNSTAT" -eq 1 ]; then
    KEEP_VN=1
    UN_VN="保留（--keep-vnstat）"
  elif [ "$OWN_VNSTAT" -eq 0 ]; then
    KEEP_VN=1
    UN_VN="保留（装探针之前就有）"
  fi

  if [ "$KEEP_VN" -eq 1 ]; then
    # 安装时把 SaveInterval 调过 1 分钟，保留 vnstat 就把原配置还回去
    step "还原 vnstat 配置（保留 vnstat）"
    if [ -f "$VNCONF_BAK" ] && [ -f "$VNCONF" ]; then
      cat "$VNCONF_BAK" > "$VNCONF" && rm -f "$VNCONF_BAK"
      UN_VN="${UN_VN}，配置已还原"
      case "$INIT" in
        systemd) systemctl restart "$(vnstat_service)" >/dev/null 2>&1 || true ;;
        openrc)  rc-service "$(vnstat_service)" restart >/dev/null 2>&1 || true ;;
        *)       service "$(vnstat_service)" restart >/dev/null 2>&1 || true ;;
      esac
    fi
  elif command -v vnstat >/dev/null 2>&1; then
    step "停用 vnstatd"
    VSVC="$(vnstat_service)"
    case "$INIT" in
      systemd) systemctl disable --now "$VSVC" >/dev/null 2>&1 || true ;;
      openrc)
        rc-service "$VSVC" stop >/dev/null 2>&1 || true
        # 只 stop 不够：runlevel 里还挂着开机自启，包一删就成了指向空文件的死链
        rc-update del "$VSVC" default >/dev/null 2>&1 || true
        ;;
      *)       service "$VSVC" stop >/dev/null 2>&1 || true ;;
    esac
    step "卸载 vnstat"
    if [ -n "$PKG" ] && pkg_remove vnstat; then
      # Alpine 的服务脚本在 vnstat-openrc 子包里，主包删了它还在 ——
      # 留着的话 rc 会一直报「程序不存在」，也挡着重装
      if [ "$PKG" = apk ]; then
        command -v rc-update >/dev/null 2>&1 && rc-update del vnstatd default >/dev/null 2>&1 || true
        pkg_remove vnstat-openrc >/dev/null 2>&1 || true
        rm -f /etc/init.d/vnstatd /etc/conf.d/vnstatd 2>/dev/null || true
      fi
      UN_VN="已移除（含数据与配置）"
      # 数据目录先停服务再删，否则 vnstatd 可能把文件又写回来
      rm -rf /var/lib/vnstat /var/lib/vnstat5 /var/lib/vnstat6
      # apk 删包时会保留被改过的 conffile（我们改过 SaveInterval），
      # /etc/vnstat.conf 和备份得自己删，否则下次重装带着旧配置跑
      rm -f "$VNCONF" "$VNCONF_BAK"
    else
      # 包没删掉就别动库和配置：vnstat 还在，删了等于把历史记录抹掉，
      # 而且它下次启动会拿默认配置从头记，比不卸载还糟。
      UN_VN="卸载失败，请手动：apt purge vnstat（或 apk del / dnf remove）"
    fi
  fi
  echo
  printf '  %s── 已卸载 ──%s\n' "$C_GB" "$C_R"
  printf '  %s面板%s    %s\n'  "$C_C" "$C_R" "${UN_PANEL}"
  printf '  %svnstat%s  %s\n'  "$C_C" "$C_R" "${UN_VN}"
  printf '  %s本地%s    %s\n'  "$C_C" "$C_R" "定时任务 · 账本 · 令牌 已清除"
  echo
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
step "检查依赖（vnstat / curl / jq）"
need=""
command -v vnstat >/dev/null 2>&1 || need="${need:+$need }vnstat"
command -v curl   >/dev/null 2>&1 || need="${need:+$need }curl"
command -v jq     >/dev/null 2>&1 || need="${need:+$need }jq"
if [ -n "$need" ]; then
  if [ -z "$PKG" ]; then
    if [ -f /etc/alpine-release ]; then
      die "缺少$need，而且这台 Alpine 上没有 apk 命令。请先恢复 apk（或从
    $ALPINE_CDN/$(alpine_branch)/community/$(alpine_arch)/
手动取 vnstat 包），再重跑本命令"
    fi
    die "缺少$need，且找不到包管理器，请手动安装"
  fi
  if [ "$PKG" = apk ]; then
    step "装 $need（本机软件库，最多 ${APK_LOCAL_WAIT} 秒）"
  else
    step "装 $need…"
  fi
  # apk 不用单独 update：--no-cache 每次都会现取索引，多这一步只是多一个卡住的点。
  case "$PKG" in
    apt) apt-get update -q -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 \
           -o Acquire::Retries=1 >/dev/null 2>&1 || true ;;
  esac
  if ! install_pkgs $need; then
    case "$PKG" in
      apk)
        die "装 $need 失败：本机软件库和镜像都不通。先确认这台机器能解析外网
    （ping -c1 mirrors.aliyun.com），再手动执行：
    apk add --repository $ALPINE_CDN/$(alpine_branch)/main --repository $ALPINE_CDN/$(alpine_branch)/community $need
然后重跑本命令"
        ;;
      *) die "装 $need 失败" ;;
    esac
  fi
  for c in $need; do
    command -v "$c" >/dev/null 2>&1 || die "$c 装完还是找不到，请手动安装后重跑"
  done
fi

# Alpine 把服务脚本拆在 vnstat-openrc 子包里：只装 vnstat 的话没有
# /etc/init.d/vnstatd，rc-service 无从拉起，vnstatd 不跑库就冻在那一刻，
# 探针会一直报同一个值，看着在跑其实早瞎了。缺了就补装，失败不中断安装。
if [ "$PKG" = apk ] && [ ! -f /etc/init.d/vnstatd ] && [ ! -f /etc/init.d/vnstat ]; then
  # Alpine 把服务脚本拆在子包里，不补装的话 vnstatd 起不来，库会冻住
  step "补装 vnstat-openrc（服务脚本在这个子包里）"
  install_pkgs vnstat-openrc \
    || warn "没装上 vnstat-openrc，vnstat 没有服务脚本，需手动启动 vnstatd"
fi
VN_VER="$(vnstat --version 2>/dev/null | head -1 | awk '{print $2}')"

# vnstat 的开机自启比什么都重要：只 start 不 enable 的话，重启后它不再累计，
# 探针会一直上报同一个冻结值，看着在跑其实早就瞎了。
step "启动 vnstatd"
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
  VN_RUN="运行中"
else
  VN_RUN="未运行"
  warn "vnstatd 没在运行，vnstat 不会累计（先手动 restart $VSVC 看看）"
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

# --------------------------------------------------------------------------
# vnstat 的翻月边界对齐到北京时间
# --------------------------------------------------------------------------
# vnstat 的 month / day 桶按**进程本地时区**滚动。系统时区是 UTC 时，它的「月」
# 在北京时间 8:00 才清零，而 CDT 免费额度按北京时间 0 点重置 —— 月初那 8 小时里
# 探针报的还是上个月的量，一台好机器可能刚装上就被判成超限。
# vnstat 没有时区配置项，只能给守护进程加环境变量 TZ（vnstat 2.x 的 --utc 是反方向，
# 帮不上忙）。改了之后历史桶不会重算，从下一个整点起按新时区归类。
#
# 但 TZ 有个能让它整个失效的开关：UseUTC=1。手册写明这时 vnstat 按 UTC 分桶，
# 「regardless of the configured system timezone」—— 环境变量管不到它。发行版
# 默认是 0，一旦被谁打开过（换配置模板、抄别人的 vnstat.conf），翻月又回到 UTC，
# 也就是北京时间 8 点清零，正是要避免的月初 8 小时。所以设 TZ 之前先把它关掉。
USEUTC_NOTE=""
apply_use_utc() {
  [ -f "$VNCONF" ] || return 0
  u="$(sed -n 's/^[[:space:]]*UseUTC[[:space:]][[:space:]]*\([0-9][0-9]*\).*/\1/p' "$VNCONF" 2>/dev/null | tail -1 || true)"
  [ "$u" = "1" ] || return 0
  [ -f "$VNCONF_BAK" ] || cp -a "$VNCONF" "$VNCONF_BAK" 2>/dev/null || true
  # 有注释掉的旧行也一起收成唯一一行有效配置：两份同名键时 vnstat 取哪个
  # 全看解析顺序，等于把翻月边界交给了运气。
  # 写回也放进 if 里判断：配置文件只读时 cat 会失败，而 set -e 在 then 分支
  # 同样生效 —— 不接住的话整个安装会在这里无声退出。
  if awk '
    /^[[:space:]]*[;#]?[[:space:]]*UseUTC[[:space:]]/ {
      if (!done) { print "UseUTC 0"; done = 1 }
      next
    }
    { print }
    END { if (!done) print "UseUTC 0" }
  ' "$VNCONF" > "$VNCONF.cdt-tmp" 2>/dev/null && ( cat "$VNCONF.cdt-tmp" > "$VNCONF" ) 2>/dev/null; then
    rm -f "$VNCONF.cdt-tmp"   # 覆盖写回，保留原 inode 与权限
    USEUTC_NOTE=" · 已关闭 UseUTC"
  else
    rm -f "$VNCONF.cdt-tmp"
    USEUTC_NOTE=" · UseUTC=1 没改掉，翻月仍按 UTC"
    warn "UseUTC 改写失败：vnstat 会按 UTC 翻月（北京时间 8 点才清零）"
  fi
}

apply_vnstat_tz() {
  # 有 tzdata 就用 Asia/Shanghai；没有（Alpine 常见）就用 POSIX 时区串 UTC-8 ——
  # POSIX 里符号是反的，UTC-8 表示 UTC+8，不依赖 zoneinfo 文件。
  # 早先这里是「没 tzdata 就跳过」，结果 vnstat 按 UTC 翻月、北京时间 8 点才清零，
  # 月初 8 小时全错，正是要避免的那种情况。
  if [ -f /usr/share/zoneinfo/Asia/Shanghai ]; then
    tz="Asia/Shanghai"
  else
    tz="UTC-8"
  fi
  # 先关 UseUTC，再设 TZ：两个都改完只重启一次，中间不留「TZ 已设、UseUTC 还开着」
  # 的状态 —— 那状态下手册说的就是「TZ 被忽略」。
  apply_use_utc
  [ -n "$VSVC" ] || return 0
  case "$INIT" in
    systemd)
      command -v systemctl >/dev/null 2>&1 || return 0
      d="/etc/systemd/system/${VSVC}.service.d"
      mkdir -p "$d" 2>/dev/null || return 0
      cat > "$d/cdt-probe-tz.conf" <<EOF
# 由 CDT-Management 流量探针写入：让 vnstat 按北京时间翻月，
# 与 CDT 免费额度（北京时间自然月）对齐。卸载探针时会删掉这个文件。
[Service]
Environment=TZ=${tz}
EOF
      systemctl daemon-reload >/dev/null 2>&1 || true
      restart_vnstat
      ;;
    openrc)
      # openrc-run 会无条件 source /etc/conf.d/<服务名>（不管 init 脚本里提没提 conf.d），
      # 所以 export TZ 写这里一定会进到 vnstatd 的环境里。
      # 原来按「init 脚本里出现 conf.d 才写」判断 —— Alpine 的 /etc/init.d/vnstatd
      # 是 #!/sbin/openrc-run 的，全文没有 conf.d 字样，于是这段被跳过，
      # vnstat 实际按系统时区翻月，等于没对齐。
      if [ -d /etc/conf.d ] || mkdir -p /etc/conf.d 2>/dev/null; then
        conf="/etc/conf.d/$VSVC"
        touch "$conf" 2>/dev/null || return 0
        grep -q '^export TZ=' "$conf" 2>/dev/null \
          || printf 'export TZ=%s\n' "$tz" >> "$conf"
        restart_vnstat
      else
        return 0
      fi
      ;;
    *) return 0 ;;
  esac
  TZ_STATE="北京时间翻月"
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
    SAVE_TXT="${cur} → ${want} 分钟"
  else
    rm -f "$VNCONF.cdt-tmp"
    warn "改写 $VNCONF 失败，SaveInterval 保持 ${cur} 分钟"
  fi
}

step "对准北京时间翻月"
TZ_STATE="翻月随系统时区"
USEUTC_NOTE=""
apply_vnstat_tz
# 摘要按**实际结果**写：TZ 没设上就写「随系统时区」，UseUTC 没关掉就把这件事
# 直接印在 vnstat 那一行。以前这里只要写配置的动作没报错就标「北京时间翻月」，
# UseUTC=1 的机器屏幕上写着已对齐、实际按 UTC 翻月，排查时最误导人。
TZ_STATE="${TZ_STATE}${USEUTC_NOTE}"

if [ "$SAVE_INTERVAL" -gt 0 ]; then
  step "调整落库间隔"
  SAVE_TXT=""
  apply_save_interval "$SAVE_INTERVAL"
  INTERVAL_TXT="${SAVE_TXT:-${SAVE_INTERVAL} 分钟}"
else
  INTERVAL_TXT="5 分钟·未改"
fi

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
    [ -e "$path" ] || continue
    name="$(basename "$path")"
    case "$name" in
      lo|docker*|veth*|br-*|virbr*|tailscale*|tun*|tap*|wg*) continue ;;
    esac
    echo "$name"
  done
}

step "识别网卡"
IFACES="$(pick_ifaces)"
[ -n "$(echo $IFACES | tr -d ' \n')" ] || die "识别不到网卡，请用 --iface 手动指定"
# 多网卡时 pick_ifaces 逐行输出，这里统一折成一行 CSV
IFACES="$(echo $IFACES)"
IFACE_CSV="$(echo "$IFACES" | tr ' ' ',')"

# --------------------------------------------------------------------------
# 拉配置（顺带验证令牌和面板可达性）
# --------------------------------------------------------------------------
step "读取面板配置"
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

# 官方接口最近一次读数，修正交互里给人做参考。优先用面板给的文本（接口几位
# 小数就几位，不经 jq 重新格式化），拿不到才退回数值字段。
# 口径是**本池合计**：同池多地域时它大于本机用量，提示语里要写明。
API_GB="$(cfg_get api_gb_text)"
[ -n "$API_GB" ] || API_GB="$(cfg_get api_gb)"
# 去掉可能带上的回车/空白：接口值后来会当数字校验，一个看不见的 \r 会让
# 安装直接 die 在「修正值必须是数字」上，报错还看不出问题在哪。
API_GB="$(printf '%s' "$API_GB" | tr -d ' \t\r\n')"
API_AT="$(cfg_get api_at)"
case "$API_AT" in ''|*[!0-9]*) API_AT=0 ;; esac

# 读数有多旧：接口是慢数据，几小时前的值拿来当参考要让人知道
api_age() {
  [ "${1:-0}" -gt 0 ] || { printf '查询时间未知'; return 0; }
  _age=$(( $(date +%s) - $1 ))
  [ "$_age" -ge 0 ] || _age=0
  if [ "$_age" -lt 60 ]; then printf '刚刚'
  elif [ "$_age" -lt 3600 ]; then printf '%d 分钟前' $((_age / 60))
  else printf '%d 小时前' $((_age / 3600))
  fi
}

# --------------------------------------------------------------------------
# 读一次 vnstat 本月读数：修正值要按它折算
# --------------------------------------------------------------------------
# 面板上给人填的是「本月已用量」（和面板显示的数字对齐），而账本里存的必须是
# 「vnstat 没记到的差额」—— 服务端算的是 probe = vnstat 值 + 账本 offset。
# 存总量会把这部分算两遍：2026-12-09 实测填 1.52、vnstat 已记 0.22，面板显示 1.74。
# 折算逻辑与下面 report.sh 里那段逐行对应（含 jsonversion 1/2 的单位差异、
# 多网卡求和），改一处必须同步另一处。
# 北京时间当月的年月，jq 里挑「当月那一条」用（%m 带前导零，去掉再比）
BJ_YM="$(month_bj)"
BJ_YEAR="${BJ_YM%%-*}"
BJ_MNUM="${BJ_YM#*-}"
BJ_MNUM="${BJ_MNUM#0}"

vnstat_month_bytes() {
  _rx=0; _tx=0; _seen=0
  for _if in $IFACES; do
    _raw="$(vnstat --json -i "$_if" 2>/dev/null || true)"
    [ -n "$_raw" ] || continue
    # 只取「日期等于北京时间当月」那一条：vnstat 只有产生流量才建当月行，
    # 月初还没跑流量时数组末尾还是上个月，直接取 last 会把上个月的量当成这个月。
    _pair="$(printf '%s' "$_raw" | jq -r --arg y "$BJ_YEAR" --arg mo "$BJ_MNUM" '
      (if ((.jsonversion // "2") | tostring) == "1" then 1024 else 1 end) as $mul
      | (.interfaces // .interface // []) as $ifs
      | (if ($ifs | length) > 0
         then [ $ifs[] | ((.traffic.month // .traffic.months) // [])[] ]
         else ((.traffic.month // .traffic.months) // [])
         end) as $m
      | ($m | map(select(
            ((.date.year // 0) | tostring) == $y
            and ((.date.month // 0) | tostring) == $mo
          )) | last) as $cur
      | if $cur == null then empty
        else "\(((($cur.rx // 0) * $mul) | floor)) \(((($cur.tx // 0) * $mul) | floor))" end
    ' 2>/dev/null || true)"
    [ -n "$_pair" ] || continue
    _rx=$((_rx + $(printf '%s' "$_pair" | awk '{print $1}')))
    _tx=$((_tx + $(printf '%s' "$_pair" | awk '{print $2}')))
    _seen=$((_seen + 1))
  done
  printf '%s %s %s\n' "$_rx" "$_tx" "$_seen"
}

V_RX=0; V_TX=0; V_SEEN=0
# 用 read 而不是 set --：位置参数已经被上面的参数解析用完，再 set -- 会把它清空，
# 以后谁在脚本后半段加一句 $@ 判断就会踩到坑。
read -r V_RX V_TX V_SEEN <<EOF
$(vnstat_month_bytes)
EOF

# 计费口径折算，与 app/probe.py 的 fold() 一致：
# 共享带宽取入/出方向较大者，弹性公网 IP 只算出方向。
NET_MODE="$(cfg_get net_mode)"
[ -n "$NET_MODE" ] || NET_MODE=eip
BASE_GB="$(awk -v m="$NET_MODE" -v rx="$V_RX" -v tx="$V_TX" 'BEGIN{
  v = (m == "shared_bw") ? (rx > tx ? rx : tx) : tx
  printf "%.2f", v / 1073741824
}')"

# 口径文案。两套口径说的是同一个数：面板 fold() 之后计入配额的那个量。
# 所以名词固定叫「计费」，方向差异只放在括号里（只算出站 / 出入取大）——
# 否则一次输出写「出站」、一次写「计费」，换台机器看就像两个不相干的数。
# USE_NAME   确认提示里的名词         本月计费
# USE_NOTE   口径注解                只算出站 / 出入取大
# USE_SHORT  短提示里的名词          计费量
case "$NET_MODE" in
  shared_bw)
    USE_NAME="本月计费"; USE_NOTE="出入取大"; USE_SHORT="计费量" ;;
  *)
    USE_NAME="本月计费"; USE_NOTE="只算出站"; USE_SHORT="计费量" ;;
esac

# --------------------------------------------------------------------------
# 本月已用量修正（可选，只在安装这一刻问；问法按 net_mode 区分方向）
# --------------------------------------------------------------------------
# 不放在面板的实例设置里：那里的值会被存下来，下个月还挂着一个上个月的数，
# 很容易忘。安装时问一次，用一次就够。
# curl | sh 时 stdin 是脚本本体，直接 read 会把后面的脚本文本读走，所以优先 /dev/tty；
# 把脚本存成文件再 sh 的时候 stdin 就是终端，退回 stdin 也能问。
#
# 两个坑，都会让整个安装静默中断（后面的落盘、装 timer 全不执行）：
#   1. 不能用 `exec 3</dev/tty` 探测：打不开时 dash/ash 直接把脚本退出，
#      而且错误已被重定向掉，用户只看到命令「跑完了」。
#   2. fd 不能只读打开：`exec 3</dev/tty` 是只读的，随后 printf 写不进去，
#      set -e 一样会把脚本带走。所以下面每次读写都用 `<>` 现开现关。
# 新版 sudo 默认 use_pty：它给命令另开一个 pty，子进程的 /dev/tty 就是那个新
# pty，而键位还挂在用户原来的终端上 —— 提示能打出来，read 永远收不到字。
# 判据：父进程是 sudo，且与我们的控制终端不是同一个（/proc/<pid>/stat 第 7 列）。
# 判不出来就返回 1，让下一条路（超时兜底）接手，绝不误伤正常终端。
tty_nr_of() { awk '{print $7}' "/proc/$1/stat" 2>/dev/null; }
sudo_pty_split() {
  [ -r /proc/self/stat ] || return 1
  [ -n "${PPID:-}" ] && [ -r "/proc/$PPID/stat" ] || return 1
  [ "$(cat "/proc/$PPID/comm" 2>/dev/null)" = sudo ] || return 1
  [ -n "$(tty_nr_of $$)" ] || return 1
  [ "$(tty_nr_of $$)" != "$(tty_nr_of "$PPID")" ]
}

pick_tty() {
  if [ -c /dev/tty ] && ( : <>/dev/tty ) 2>/dev/null; then
    TTY=/dev/tty
  elif [ -t 0 ]; then
    TTY=stdin
  else
    return 1
  fi
}

# use_pty 下把输入通道换回用户真正的终端。
# sudo 虽然把命令塞进了新 pty，但它自己的 stdout/stderr 仍然接在原终端上（输出
# 得让用户看见），所以从 /proc/<sudo>/fd 能反查出那块 pts，直接拿来读写就能收到
# 键位 —— 用户什么都不用改，照常回车。反查不到（输出被重定向、fd 已关）才退回
# 「用接口读数」，不至于卡在这儿。
# 排除自己那块 slave：$$ 的 fd/0 指向的就是 sudo 新造的 pty，读它永远是空的。
sudo_tty() {
  _own="$(readlink "/proc/$$/fd/0" 2>/dev/null || true)"
  for _fd in 1 2 0; do
    _cand="$(readlink "/proc/$PPID/fd/$_fd" 2>/dev/null || true)"
    case "$_cand" in
      /dev/pts/*|/dev/tty[0-9]*|/dev/console) ;;
      *) continue ;;
    esac
    [ -c "$_cand" ] || continue
    if [ "$_cand" = "$_own" ]; then continue; fi
    printf '%s\n' "$_cand"
    return 0
  done
  return 1
}

# 返回 0 = TTY 已经能用；1 = 修不了，交给调用方走兜底
fix_tty() {
  if [ -n "${TTY_FIXED:-}" ]; then TTY="$TTY_FIXED"; return 0; fi
  if sudo_pty_split; then
    _fixed="$(sudo_tty)" || return 1
    TTY_FIXED="$_fixed"; TTY="$_fixed"
    warn "sudo 换了输入通道（use_pty），已改从 ${_fixed} 读取"
    return 0
  fi
  pick_tty
}

say() {
  if [ "$TTY" = stdin ]; then
    printf '%s\n' "$*" 2>/dev/null || true
  else
    printf '%s\n' "$*" >"$TTY" 2>/dev/null || true
  fi
}

# 读一行到全局 ans。带 ASK_TIMEOUT 超时：终端还在、但输入进不来时
# （进程被挂起、读写落到了别的 pts），不能无限等 —— 超时按「回车」处理，
# 用接口读数把安装走完，绝不把后半段（落盘、装定时）扔在这儿。
# ASK_TO=1 表示这次是超时/EOF，不是真按了回车，提示语要分开说。
# 读一行到 $ans，返回 0 = 读到，非 0 = 超时 / EOF / 读不了。
# 三种实现按可用性降级；只在 fix_tty 确认有可用终端之后才调用。
read_line() {
  ans=""
  if [ -n "$READ_T" ]; then
    if [ "$TTY" = stdin ]; then
      IFS= read -r $READ_T ans || return 2
    else
      IFS= read -r $READ_T ans <"$TTY" || return 2
    fi
    return 0
  fi
  if command -v timeout >/dev/null 2>&1; then
    # 读终端必须带 --foreground（见文件头 TIMEOUT_FG 的注释）；读管道/文件
    # 不带也无所谓，此时没有控制终端可抢。
    if [ "$TTY" != stdin ] && [ -z "$TIMEOUT_FG" ]; then
      :   # 不支持 --foreground：读终端只能用下面的阻塞读，别再套 timeout
    else
      # `|| return 2` 既把超时当「没读到」，也让赋值语句待在 and-or 列表里，
      # 不会被 set -e 当成致命错误退出。
      if [ "$TTY" = stdin ]; then
        ans="$(timeout $TIMEOUT_FG "$ASK_TIMEOUT" \
               sh -c 'IFS= read -r _l && printf "%s" "$_l"')" || return 2
      else
        ans="$(timeout $TIMEOUT_FG "$ASK_TIMEOUT" \
               sh -c 'IFS= read -r _l && printf "%s" "$_l"' <"$TTY")" || return 2
      fi
      return 0
    fi
  fi
  # 极精简环境（无 read -t、无 timeout）：阻塞读。前面已经确认提示符
  # 打得到终端，正常敲字就能过；真没人敲就一直等，比静默跳过更符合预期。
  if [ "$TTY" = stdin ]; then
    IFS= read -r ans || return 2
  else
    IFS= read -r ans <"$TTY" || return 2
  fi
  return 0
}

# 这一步到底会不会自动超时：只看提示文案，行为由 read_line 自己决定。
ask_can_timeout() {
  if [ -n "$READ_T" ]; then return 0; fi
  if ! command -v timeout >/dev/null 2>&1; then return 1; fi
  if [ "$TTY" = stdin ]; then return 0; fi
  if [ -n "$TIMEOUT_FG" ]; then return 0; fi
  return 1
}

ask() {
  ASK_TO=0
  if [ "$TTY" = stdin ]; then
    printf '  > ' 2>/dev/null || true
  else
    printf '  > ' >"$TTY" 2>/dev/null || true
  fi
  if ! read_line; then ans=""; ASK_TO=1; fi
  return 0
}

ask_offset() {
  # $1：回车即保留的原值（账本里的**差额**，空 = 首次安装，回车不填）
  # $2：展示用的「本月已用量」= 差额 + vnstat 已记，只用于提示语
  cur="${1:-}"
  cur_total="${2:-}"
  if ! fix_tty; then
    # sudo 换了输入通道、又反查不到原终端：键位到不了这里，摆提示符只是让人
    # 白等，直接按「回车」处理，并把取值说清楚。
    if sudo_pty_split; then
      if [ -n "$API_GB" ] && ! awk -v o="$API_GB" -v q="$QUOTA" 'BEGIN{exit !(q>0 && o>q)}'; then
        OFFSET="$API_GB"; OFFSET_IS_TOTAL=1
        warn "sudo 隔开了输入通道（use_pty），直接用接口读数：本月计费 ${API_GB} GB"
      elif [ -n "$cur" ]; then
        OFFSET="$cur"
        warn "sudo 隔开了输入通道（use_pty），沿用当前：本月计费 ${cur_total:-$cur} GB"
      else
        warn "sudo 隔开了输入通道（use_pty），本月计费不填"
      fi
      say "  要手填本机用量：重跑并加 --offset 12.5"
    else
      warn "没有可用的交互终端，跳过修正值（要填就重跑并加 --offset 12.5）"
    fi
    return 0
  fi

  say ""
  if ask_can_timeout; then
    step "校准本月用量（${ASK_TIMEOUT} 秒无输入自动继续）"
  else
    step "校准本月用量（等你输入）"
  fi
  if [ -n "$API_GB" ]; then
    say "  接口读数 ${API_GB} GB（本池合计 · ${USE_NOTE} · $(api_age "$API_AT")）"
    say "  本月计费流量（GB），回车 = ${API_GB}（实例静置几小时后更准）"
  elif [ -n "$cur" ]; then
    say "  本月计费流量（GB，${USE_NOTE}），回车 = 保留当前 ${cur_total:-$cur}"
  else
    say "  本月计费流量（GB，${USE_NOTE}），回车 = 不填"
  fi
  tries=0
  while [ "$tries" -lt 3 ]; do
    ask
    if [ "${ASK_TO:-0}" -eq 1 ]; then
      # `> ` 没带换行，超时得自己补一行，否则提示会跟提示符挤在一起
      say ""
      say "  没读到输入，已按默认值继续（要手填就重跑并加 --offset）"
    fi
    ans="$(printf '%s' "$ans" | tr -d ' \t\r')"
    if [ -z "$ans" ]; then
      # 回车直接用接口读数：它是最省事的起点，比让人自己去看面板准得多。
      # 同池多机时接口是合计值，可能超过本机配额 —— 那就退回保留原值。
      if [ -n "$API_GB" ] && ! awk -v o="$API_GB" -v q="$QUOTA" 'BEGIN{exit !(q>0 && o>q)}'; then
        OFFSET="$API_GB"
        OFFSET_IS_TOTAL=1
      else
        if [ -n "$API_GB" ]; then
          say ""
          warn "接口读数 ${API_GB} GB 超过本机配额 ${QUOTA} GB（同池多机合计），请手填本机${USE_SHORT}"
        fi
        if [ -n "$cur" ]; then OFFSET="$cur"; fi
      fi
      break
    fi
    case "$ans" in
      *[!0-9.]*) say ""; warn "要填数字，单位 GB，例如 12.5"; tries=$((tries + 1)); continue ;;
    esac
    over=0
    if awk -v q="$QUOTA" 'BEGIN{exit !(q>0)}'; then
      awk -v o="$ans" -v q="$QUOTA" 'BEGIN{exit !(o<=q)}' || over=1
    fi
    if [ "$over" -eq 1 ]; then
      say ""
      warn "${ans} GB 超过配额 ${QUOTA} GB，请填本机${USE_SHORT}"
      tries=$((tries + 1))
      continue
    fi
    OFFSET="$ans"
    OFFSET_IS_TOTAL=1
    break
  done
}

# 是否询问：回车/直接跳过一律按「不改」处理，避免重跑安装的人被一串问题拦住
ask_yes() {
  if ! fix_tty; then return 1; fi
  say ""
  say "  $*"
  ask
  if [ "${ASK_TO:-0}" -eq 1 ]; then
    say ""
    say "  没读到输入，按「不改」继续"
  fi
  case "$(printf '%s' "$ans" | tr -d ' \t\r')" in
    y|Y|yes|YES|Yes|是) return 0 ;;
    *) return 1 ;;
  esac
}

# 探针是否已经装过：令牌 + 上报脚本都在，才认为是「装过」
INSTALLED=0
if [ -f "$STATE_DIR/token" ] && [ -f "$LIB_DIR/report.sh" ]; then INSTALLED=1; fi

if [ "$OFFSET_SET" -eq 0 ]; then
  KEPT=""
  if [ "$DO_RESET" -eq 0 ] && [ -f "$STATE_FILE" ]; then
    KEPT="$(jq -r --arg m "$(month_bj)" \
      'if .offset_month==$m and (.offset_gb // 0) > 0 then (.offset_gb | tostring) else "" end' \
      "$STATE_FILE" 2>/dev/null || true)"
    # 账本的语义版本：老版本存的是「本月已用总量」，新版存「差额」。
    # 老账本没有这个字段，按 total 处理 —— 升级脚本后重跑一次，读数才不会继续虚高
    # （用户填 1.52、vnstat 已记 0.22，老语义会算成 1.74）。
    KEPT_KIND="$(jq -r --arg m "$(month_bj)" \
      'if .offset_month==$m then (.offset_kind // "total") else "" end' \
      "$STATE_FILE" 2>/dev/null || true)"
    if [ -n "$KEPT" ] && [ "$KEPT_KIND" != "diff" ]; then
      KEPT="$(awk -v t="$KEPT" -v b="$BASE_GB" 'BEGIN{v=t-b; if(v<0)v=0; printf "%.2f", v}')"
    fi
  fi
  if [ "$INSTALLED" -eq 1 ]; then
    # 重跑安装脚本：已经装过，修正值沿用现行账本，只问一句要不要改。
    # 原来的做法是「本月填过就直接沿用、不追问」，用户想改只能自己记得加 --offset。
    # 账本里存的是差额，展示给人看要换回「本月已用量」，否则他看到 1.31 会以为没生效。
    KEPT_TOTAL=""
    if [ -n "$KEPT" ]; then
      KEPT_TOTAL="$(awk -v o="$KEPT" -v b="$BASE_GB" 'BEGIN{printf "%.2f", o + b}')"
    fi
    if ask_yes "${USE_NAME} ${KEPT_TOTAL:-未设} GB，要改吗？（y = 改，回车 = 不改）"; then
      ask_offset "$KEPT" "$KEPT_TOTAL" || true
    elif [ -n "$KEPT" ]; then
      OFFSET="$KEPT"
    fi
  else
    # 首次安装：交互失败（终端被抢、写不进去）也只是拿不到修正值，绝不能中断安装
    ask_offset "" "" || true
  fi
fi

# 修正值必须是数字，且不能超过配额：单机用量不可能超过整包额度，超了就是填错了。
# 两件事分开校验 —— 混在一起报「超过配额」会把人带偏。
case "$OFFSET" in
  ''|*[!0-9.]*) die "修正值必须是数字（单位 GB），当前：$OFFSET" ;;
esac
if ! awk -v o="$OFFSET" -v q="$QUOTA" 'BEGIN{exit !(o<=q)}'; then
  die "填的 ${OFFSET} GB 超过配额 ${QUOTA} GB，请填本机${USE_SHORT}"
fi

# 填进来的若是「本月已用量」，落盘前换成差额：服务端算的是 probe = vnstat 值 + offset，
# 直接存已用量会把 vnstat 已经记到的那部分算两遍（填 1.52 + vnstat 0.22 = 1.74）。
# 填得比 vnstat 已记的还小（含填 0 想取消）→ 差额归 0，以 vnstat 读数为准。
# 单独成函数：演示/自检可以直接喂值跑，不用整段安装。
normalize_offset() {
  OFFSET_TOTAL="$OFFSET"
  if [ "$OFFSET_IS_TOTAL" -eq 1 ]; then
    OFFSET="$(awk -v t="$OFFSET_TOTAL" -v b="$BASE_GB" 'BEGIN{
      v = t - b
      if (v < 0) v = 0
      printf "%.2f", v
    }')"
  else
    # 回车保留的旧差值：已用量要加回 vnstat 已记的部分，只用于提示
    OFFSET_TOTAL="$(awk -v o="$OFFSET" -v b="$BASE_GB" 'BEGIN{printf "%.2f", o + b}')"
  fi
}
normalize_offset

step "写入探针配置"
# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------
# vnstat 的归属要在写 token 之前定：有 own_vnstat 记录就沿用，
# 老版本探针没这条记录（但有 token）说明 vnstat 就是它装的 —— 卸载才敢删。
# 只有「探针是新的、vnstat 又早就在机器上」这一种情况记 0，卸载时保留。
if [ -f "$STATE_DIR/own_vnstat" ]; then
  OWN_VNSTAT="$(cat "$STATE_DIR/own_vnstat" 2>/dev/null || echo 1)"
elif [ -f "$STATE_DIR/token" ]; then
  OWN_VNSTAT=1
elif [ "$VNSTAT_PREEXIST" -eq 1 ]; then
  OWN_VNSTAT=0
else
  OWN_VNSTAT=1
fi
case "$OWN_VNSTAT" in 0|1) : ;; *) OWN_VNSTAT=1 ;; esac

mkdir -p "$STATE_DIR" "$LIB_DIR" "$(dirname "$STATE_FILE")"
chmod 700 "$STATE_DIR"
umask 077
printf '%s' "$OWN_VNSTAT" > "$STATE_DIR/own_vnstat"
printf '%s' "$CDT_TOKEN" > "$STATE_DIR/token"
printf '%s' "$CDT_BASE"  > "$STATE_DIR/base"
printf '%s' "$IFACE_CSV" > "$STATE_DIR/iface"
chmod 600 "$STATE_DIR/token" "$STATE_DIR/base" "$STATE_DIR/iface" "$STATE_DIR/own_vnstat"

if [ "$DO_RESET" -eq 1 ]; then
  rm -f "$STATE_FILE"
fi

if [ ! -f "$STATE_FILE" ]; then
  # CDT 免费额度按北京时间自然月重置，账本也跟着北京时间翻月，
  # 与面板的显示时区无关（面板时区是用户可改的）。
  MONTH="$(month_bj)"
  jq -n --arg m "$MONTH" --argjson o "$OFFSET" \
    '{month:$m, peak_gb:0, offset_gb:$o, offset_month:$m, peak_at:0, offset_kind:"diff"}' > "$STATE_FILE"
else
  # 账本已存在（重装、或改了 --offset 重跑）：本月修正值无条件写回。
  # 条件不能写成「OFFSET > 0」—— 用户想把修正值清掉时填的就是 0，按 >0 判断
  # 会把旧值留在账本里，report.sh 照旧把上个月的修正值加进读数，等于清不掉。
  # 跨月也照写 —— peak 由 report.sh 按月份自己归零，offset 跟 offset_month 走，
  # 这里只需要把月份改成当月。
  MONTH="$(month_bj)"
  tmp_state="$(mktemp)"
  if jq --arg m "$MONTH" --argjson o "$OFFSET" \
      '.offset_gb=$o | .offset_month=$m | .offset_kind="diff"' "$STATE_FILE" > "$tmp_state" 2>/dev/null; then
    mv "$tmp_state" "$STATE_FILE"
  else
    rm -f "$tmp_state"
  fi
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
LOCK_DIR=/var/lib/cdt-probe/.lock

read_file() { [ -f "$1" ] && cat "$1" || echo ""; }

# 互斥：systemd 的 oneshot 不会重入，cron 会 —— 一次上报最坏 25 秒 curl，
# 前一轮还没跑完 crond 又拉一次，两个进程同时读改写账本就互相截断。
# busybox 的 flock 不一定编译进来，这里统一用 mkdir 做锁，并顺手接管
# 被 kill -9 留下的死锁（目录里的 pid 已经不在了）。
mkdir -p "$(dirname "$STATE_FILE")" 2>/dev/null || true
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  HOLDER="$(cat "$LOCK_DIR/pid" 2>/dev/null || echo "")"
  if [ -n "$HOLDER" ] && kill -0 "$HOLDER" 2>/dev/null; then
    echo "上一次上报还没结束（pid $HOLDER），跳过本轮" >&2
    exit 0
  fi
  rm -rf "$LOCK_DIR" 2>/dev/null || true
  mkdir "$LOCK_DIR" 2>/dev/null || exit 0
fi
printf '%s' "$$" > "$LOCK_DIR/pid" 2>/dev/null || true
trap '[ "$(cat "$LOCK_DIR/pid" 2>/dev/null)" = "$$" ] && rm -rf "$LOCK_DIR" 2>/dev/null || true' EXIT INT TERM HUP

BASE="$(read_file "$STATE_DIR/base")"
TOKEN="$(read_file "$STATE_DIR/token")"
IFACES="$(read_file "$STATE_DIR/iface" | tr ',' ' ')"
[ -n "$BASE" ] && [ -n "$TOKEN" ] || { echo "探针未配置（缺 base/token），跳过" >&2; exit 1; }
[ -n "$(echo "$IFACES" | tr -d ' ')" ] || { echo "没有网卡可统计，跳过" >&2; exit 1; }

# 北京时间当月的兜底：Alpine 基础镜像没有 tzdata，TZ=Asia/Shanghai 找不到
# zoneinfo 时 musl 会静默按 UTC 算，月初 8 小时就记成上个月，服务端校验不过
# 直接丢上报。UTC-8 是等价的 UTC+8 POSIX TZ 串，不依赖 zoneinfo。
MONTH="$(
  if [ -f /usr/share/zoneinfo/Asia/Shanghai ]; then
    TZ=Asia/Shanghai date +%Y-%m
  else
    TZ=UTC-8 date +%Y-%m
  fi
)"
# 拆成年月给 jq 用：只认「日期等于北京时间当月」那条，月初才不会拿上个月的数
YEAR="${MONTH%%-*}"
MNUM="${MONTH#*-}"
MNUM="${MNUM#0}"
# ---------------------------------------------------------------------------
# vnstat 到底活着没有
# ---------------------------------------------------------------------------
# 以前这里写死 vnstat_ok:true。vnstatd 停掉、库冻在最后一刻之后，CLI 读出来的
# 还是那份旧数字，脚本照常上报，probe_last_at 一直新鲜 —— 面板显示探针正常，
# 实际早就不涨了。判定取大，它只会低估、不会误停，但「坏了」这件事必须能被看见：
# 服务端拿到 vnstat_ok=false 就不落库、不刷新时间戳，5 分钟后自动回退纯 API。
#
# 三道证据，任一不成立就算不健康：
#   1. vnstatd 进程在（库在内存里累加，进程没了就不再有新数）
#   2. 库文件的 mtime 在动（进程卡住 / 磁盘满 / 时钟跳时这一层能抓到）
#   3. vnstat --json 能读出来（库损坏、权限错时 CLI 会非零退出）
VNCONF=/etc/vnstat.conf
V_OK=1
V_WHY=""

proc_alive() {   # $1 = 进程名。只看 /proc/*/comm，不赌 pgrep/ps 装没装全
  _seen=0
  for _f in /proc/[0-9]*/comm; do
    [ -r "$_f" ] || continue
    if read -r _c < "$_f" 2>/dev/null; then
      _seen=$((_seen + 1))
      [ "$_c" = "$1" ] && return 0
    fi
  done
  # 一个进程名都读不到 = 这个环境不让看 /proc，判不了就别误报成故障
  [ "$_seen" -eq 0 ] && return 0
  return 1
}

vconf_get() {   # $1 = 纯数字键，取最后一行的值（vnstat 以最后出现的为准）
  [ -f "$VNCONF" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]][[:space:]]*\([0-9][0-9]*\).*/\1/p" "$VNCONF" 2>/dev/null | tail -1 || true
}

vconf_str() {
  [ -f "$VNCONF" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]][[:space:]]*\([^[:space:];#]*\).*/\1/p" "$VNCONF" 2>/dev/null | tail -1 || true
}

if ! proc_alive vnstatd; then
  V_OK=0; V_WHY="vnstatd 没有运行"
fi

# 新鲜度：SaveInterval 被压到 1 分钟后，5 分钟不落盘就算冻结（阈值取 3 倍间隔
# 与 5 分钟里的大者，容忍几轮抖动）。读不到库文件就不判 —— 路径猜错误报比漏报更糟。
if [ "$V_OK" -eq 1 ]; then
  DB_DIR="$(vconf_str DatabaseDir)"
  [ -n "$DB_DIR" ] || DB_DIR=/var/lib/vnstat
  NEWEST=0
  for _f in "$DB_DIR/vnstat.db" "$DB_DIR/vnstat.db-wal" "$DB_DIR/vnstat.db-shm" "$DB_DIR/vnstat.db-journal"; do
    [ -f "$_f" ] || continue
    _t="$(stat -c %Y "$_f" 2>/dev/null || echo 0)"
    case "$_t" in ''|*[!0-9]*) _t=0 ;; esac
    if [ "$_t" -gt "$NEWEST" ] 2>/dev/null; then NEWEST="$_t"; fi
  done
  if [ "$NEWEST" -gt 0 ]; then
    _save="$(vconf_get SaveInterval)"
    [ -n "$_save" ] || _save=5
    THR=$((_save * 60 * 3))
    [ "$THR" -lt 300 ] && THR=300
    AGE=$(( $(date +%s) - NEWEST ))
    if [ "$AGE" -gt "$THR" ]; then
      V_OK=0; V_WHY="数据库已经 ${AGE} 秒没有落盘（vnstatd 可能卡住）"
    fi
  fi
fi

RX=0
TX=0
SEEN=0

for iface in $IFACES; do
  if ! raw="$(vnstat --json -i "$iface" 2>/dev/null)"; then
    V_OK=0; V_WHY="vnstat --json -i $iface 读不出来"
    continue
  fi
  if [ -z "$raw" ]; then
    V_OK=0; V_WHY="vnstat --json -i $iface 输出为空"
    continue
  fi
  pair="$(printf '%s' "$raw" | jq -r --arg y "$YEAR" --arg mo "$MNUM" '
    (if ((.jsonversion // "2") | tostring) == "1" then 1024 else 1 end) as $mul
    | (.interfaces // .interface // []) as $ifs
    | (if ($ifs | length) > 0
       then [ $ifs[] | ((.traffic.month // .traffic.months) // [])[] ]
       else ((.traffic.month // .traffic.months) // [])
       end) as $m
    | ($m | map(select(
          ((.date.year // 0) | tostring) == $y
          and ((.date.month // 0) | tostring) == $mo
        )) | last) as $cur
    | if $cur == null then empty
      else "\(((($cur.rx // 0) * $mul) | floor)) \(((($cur.tx // 0) * $mul) | floor))" end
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

# 本月的条目不存在时不再跳过上报。以前是 `exit 2`：月初北京时间 0 点 vnstat
# 归零，到第一笔流量出现之前面板一条上报都收不到，5 分钟就把健康机器标成过期。
# 现在照常报（rx/tx 就是 0，连着账本里的补差）—— 服务端 merge 取大，报 0 不会
# 把判定拉低；账本 peak 一起带上，库被删或重装时读数也不会掉回 0。
# 唯一要单独喊出来的是「探针坏了」：这时 vnstat_ok=false，服务端丢弃本次并标过期。
if [ "$V_OK" -eq 0 ]; then
  echo "vnstat 不健康：${V_WHY}；本次带 vnstat_ok=false 上报" >&2
fi

BODY="$(jq -n \
  --arg iface "$(echo $IFACES | tr ' ' ',')" \
  --argjson rx "$RX" --argjson tx "$TX" \
  --argjson offset "$OFFSET" --argjson peak "$PEAK" \
  --arg month "$MONTH" \
  --argjson vok "$(if [ "$V_OK" -eq 1 ]; then echo true; else echo false; fi)" \
  '{iface:$iface, rx:$rx, tx:$tx, offset_gb:$offset, peak_gb:$peak, month:$month, vnstat_ok:$vok}')"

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
  # 账本必须原子落盘：直接 `jq ... > $STATE_FILE` 是先截断再写，中途被 kill、
  # 掉电或磁盘满就留下一个空文件，下次读出来 PEAK/OFFSET 全变 0，修正值被
  # 静默丢掉（读数从 6.5 掉回 0.2），而且没有任何告警。
  STATE_TMP="$STATE_FILE.tmp.$$"
  if jq -n --arg m "$MONTH" --argjson p "$NEWPEAK" --argjson o "$OFFSET" \
    --arg om "$([ "$(awk -v o="$OFFSET" 'BEGIN{print (o>0?1:0)}')" = "1" ] && echo "$MONTH" || echo "")" \
    --argjson t "$(date +%s)" \
    '{month:$m, peak_gb:$p, offset_gb:$o, offset_month:$om, peak_at:$t, offset_kind:"diff"}' > "$STATE_TMP" 2>/dev/null; then
    mv -f "$STATE_TMP" "$STATE_FILE"
  else
    rm -f "$STATE_TMP"
  fi
  echo "探针 $(printf '%s' "$RESP" | jq -r '.probe_gb') GB · API $(printf '%s' "$RESP" | jq -r '.api_gb') GB · 判定 $(printf '%s' "$RESP" | jq -r '.used_gb') GB"
  exit 0
fi

echo "面板未接受本次上报：$(printf '%s' "$RESP" | jq -r '.reason // "未知"')" >&2
exit 1
SH
chmod 755 "$LIB_DIR/report.sh"

step "安装定时上报"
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
OnBootSec=30s
OnUnitActiveSec=${INTERVAL}s
AccuracySec=5s
Unit=$SERVICE.service

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload >/dev/null 2>&1
    systemctl enable --now "$SERVICE.timer" >/dev/null 2>&1 || die "定时器启动失败"
    SCHED_TXT="每 ${INTERVAL} 秒（timer）"
    ;;
  *)
    MIN=$((INTERVAL / 60))
    [ "$MIN" -ge 1 ] || MIN=1
    LINE="*/$MIN * * * * /bin/sh $LIB_DIR/report.sh >/dev/null 2>&1 $CRON_TAG"
    cron_remove
    # 写在哪儿要看 crond 的实现，不是看目录存不存在：
    # busybox crond（Alpine 默认）只读 /etc/crontabs，完全不看 /etc/cron.d；
    # 反过来 Debian 系的 cron 只读 /etc/cron.d，没有 /etc/crontabs。
    # 原来按「/etc/cron.d 存在」判断，Alpine 上只要别的包建过这个目录，
    # 任务就会写进一个没人读的地方，探针看着装好了却永远不上报。
    if [ -d /etc/crontabs ] || [ ! -d /etc/cron.d ]; then
      mkdir -p /etc/crontabs
      printf '%s\n' "$LINE" >> /etc/crontabs/root
      chmod 600 /etc/crontabs/root
    else
      printf 'SHELL=/bin/sh\n%s\n' "$LINE" > /etc/cron.d/cdt-probe
      chmod 644 /etc/cron.d/cdt-probe
    fi
    # crond 没跑的话定时任务等于没装，这里顺手拉起来并设成开机自启
    if [ "$INIT" = openrc ]; then
      rc-update add crond default >/dev/null 2>&1 || true
      rc-service crond start >/dev/null 2>&1 || true
    elif command -v crond >/dev/null 2>&1; then
      crond >/dev/null 2>&1 || true
    fi
    # 精简 Alpine 可能没装 busybox-initscripts，rc-service crond 会静默失败
    if command -v pgrep >/dev/null 2>&1 && ! pgrep -x crond >/dev/null 2>&1; then
      warn "crond 没在运行，定时上报不会触发（手动 rc-service crond start，或装上 busybox-initscripts）"
    fi
    SCHED_TXT="每 ${MIN} 分钟（cron）"
    ;;
esac

# --------------------------------------------------------------------------
# 首次上报 + 结果
# --------------------------------------------------------------------------
step "首次上报"
RC=0
REPORT_OUT="$(/bin/sh "$LIB_DIR/report.sh" 2>&1)" || RC=$?
# 三种「没报成」要分开说：被面板限速、vnstat 没就绪、真失败。
# 以前还有个 exit 2「攒数据中」，现在月初归零也老实报 0，这条路径没有了。
case "$RC" in
  0) REPORT_TXT="首次成功" ;;
  3) REPORT_TXT="首次跳过（面板刚收过同样读数）" ;;
  *)
    REPORT_LAST="$(printf '%s' "$REPORT_OUT" | tail -1)"
    case "$REPORT_LAST" in
      *"vnstat 未就绪"*)
        REPORT_TXT="首次未接受（vnstat 未就绪，面板先按接口读数走，恢复后自动补）" ;;
      *) REPORT_TXT="首次失败：$REPORT_LAST" ;;
    esac
    ;;
esac

# 本月读数
S_RX=0; S_TX=0; S_SEEN=0
if command -v vnstat >/dev/null 2>&1; then
  read -r S_RX S_TX S_SEEN <<EOF
$(vnstat_month_bytes)
EOF
fi
# 计费口径的读数（与面板 fold 一致），不是 rx+tx 的合计 —— 弹性公网 IP 只算出站，
# 把入站加进来会给出一个面板上永远对不上的数。两套口径同一个写法：主数是计费量，
# 括号里始终给出出站 / 入站，口径差异由上一行网卡的注解说明。
S_BASE_B="$(awk -v m="$NET_MODE" -v rx="${S_RX:-0}" -v tx="${S_TX:-0}" 'BEGIN{
  print (m == "shared_bw") ? (rx > tx ? rx : tx) : tx
}')"
# 拆成三段，好让「计费 x GB」这个主数单独上色，括号里的明细保持原色。
MONTH_MAIN=""; MONTH_SUB=""
if [ "${S_SEEN:-0}" -eq 0 ] || { [ "${S_RX:-0}" -eq 0 ] && [ "${S_TX:-0}" -eq 0 ]; }; then
  # vnstat 刚落库时本月段是空的。以前这里只打一句「暂无数据」，把已经知道的
  # 总量和补差一起吞了，摘要等于半张空表。有修正值就把那部分照实写出来。
  if awk -v o="${OFFSET_TOTAL:-0}" 'BEGIN{exit !(o>0)}'; then
    MONTH_MAIN="计费 ${OFFSET_TOTAL} GB"
    MONTH_SUB="（接口读数口径 · 本机 vnstat 刚落库，稍后自动接上）"
  else
    MONTH_MAIN="暂无数据"
    MONTH_SUB="（落库 ${INTERVAL_TXT}，稍后出现）"
  fi
else
  # 主数是「面板口径」的计费量 = vnstat 读数 + 补差，不是单看 vnstat。
  # 刚接上补差时 vnstat 还是 0，只打 vnstat 的数会显示 0.00，跟面板差了整整一个补差。
  MONTH_MAIN="计费 $(awk -v b="$S_BASE_B" -v o="${OFFSET:-0}" 'BEGIN{printf "%.2f", b / 1073741824 + o}') GB"
  MONTH_SUB="（出站 $(gb_of "$S_TX") · 入站 $(gb_of "$S_RX")"
  if awk -v o="$OFFSET" 'BEGIN{exit !(o>0)}'; then
    MONTH_SUB="${MONTH_SUB} · 补差 ${OFFSET}"
  fi
  MONTH_SUB="${MONTH_SUB}）"
fi

echo
printf '  %s── 安装完成 ──%s\n' "$C_GB" "$C_R"
if awk -v q="$QUOTA" 'BEGIN{exit !(q>0)}'; then QUOTA_TXT=" · ${QUOTA} GB/月"; else QUOTA_TXT=""; fi
if [ -z "$MODE_LABEL" ]; then MODE_TXT=""; else MODE_TXT=" · ${MODE_LABEL}（${USE_NOTE}）"; fi
printf '  %s实例%s    %s\n' "$C_C" "$C_R" "${LABEL:-未知} · ${POOL_CN}${QUOTA_TXT}"
printf '  %s网卡%s    %s\n' "$C_C" "$C_R" "${IFACE_CSV}${MODE_TXT}"
printf '  %svnstat%s  %s\n' "$C_C" "$C_R" "${VN_VER} · ${VN_RUN} · 落库 ${INTERVAL_TXT} · ${TZ_STATE}"
printf '  %s本月%s    %s%s\n' "$C_C" "$C_R" "$MONTH_MAIN" "$MONTH_SUB"
printf '  %s上报%s    %s\n' "$C_C" "$C_R" "${SCHED_TXT} · ${REPORT_TXT}"
echo
