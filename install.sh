#!/usr/bin/env bash
# CDT-Management 一键安装（内部走 docker run，不需要 docker compose 插件）
#
#   curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | bash
#
# 可覆盖的变量：
#   PORT=18282            宿主机端口，默认 8282（升级时未传则自动继承原容器端口）
#   DIR=/srv/cdt          数据目录，默认 /opt/docker/cdt-management（升级时未传则自动继承原目录）
#   NO_DOCKER_INSTALL=1   没装 Docker 时不要自动装，直接报错退出
#   IMAGE=...             自备镜像地址（默认 ghcr.io/beacherz/cdt-management:latest）
#   UNINSTALL=1           卸载本项目（容器、镜像、数据目录一起删，要确认）
#   UNINSTALL=docker      连 Docker 一起卸
#
# 已装过时重跑同一条命令，会先在终端里选：1 检查更新 / 2 卸载 / 3 卸载并卸 Docker。
# 非交互环境（没有终端）不询问，直接比对镜像升级。
set -euo pipefail

IMAGE="${IMAGE:-ghcr.io/beacherz/cdt-management:latest}"
NAME="cdt-management"
PORT_EXPLICIT="${PORT:+1}"
DIR_EXPLICIT="${DIR:+1}"
PORT="${PORT:-8282}"
DIR="${DIR:-/opt/docker/cdt-management}"
VER_LABEL="cn.cdt-management.version"
REV_LABEL="org.opencontainers.image.revision"

say() { printf '\033[32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[!]\033[0m %s\n' "$*"; }
die() { printf '\033[31m错误:\033[0m %s\n' "$*" >&2; exit 1; }

# commit / 构建号只显示前 7 位，与 sha-xxxxxxx 保持一致
short() { printf '%s' "${1:-未知}" | cut -c1-7; }

image_version() {
    docker image inspect -f "{{index .Config.Labels \"$VER_LABEL\"}}" "$IMAGE" 2>/dev/null || true
}

container_version() {
    docker inspect -f "{{index .Config.Labels \"$VER_LABEL\"}}" "$NAME" 2>/dev/null || true
}

image_revision() {
    docker image inspect -f "{{index .Config.Labels \"$REV_LABEL\"}}" "$IMAGE" 2>/dev/null || true
}

container_revision() {
    docker inspect -f "{{index .Config.Labels \"$REV_LABEL\"}}" "$NAME" 2>/dev/null || true
}

image_id() {
    docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true
}

container_image_id() {
    docker inspect -f '{{.Image}}' "$NAME" 2>/dev/null || true
}

format_ver() {
    local ver="${1:-}"
    [ "$ver" = "<no value>" ] && ver=""
    case "$ver" in
        '') printf '未知' ;;
        v*|V*) printf '%s' "$ver" ;;
        [0-9]*) printf 'v%s' "$ver" ;;
        *) printf '%s' "$ver" ;;
    esac
}

HOST_IP=""
INHERITED_ENVS=""
HAS_CUSTOM_UID=0

inherit_container_config() {
    if [ -z "$PORT_EXPLICIT" ]; then
        local old_port old_ip
        old_port="$(docker inspect -f '{{range $p, $conf := .HostConfig.PortBindings}}{{if eq $p "8080/tcp"}}{{(index $conf 0).HostPort}}{{end}}{{end}}' "$NAME" 2>/dev/null || true)"
        old_ip="$(docker inspect -f '{{range $p, $conf := .HostConfig.PortBindings}}{{if eq $p "8080/tcp"}}{{(index $conf 0).HostIp}}{{end}}{{end}}' "$NAME" 2>/dev/null || true)"
        case "$old_port" in
            ''|*[!0-9]*) ;;
            *) PORT="$old_port" ;;
        esac
        case "$old_ip" in
            ''|'0.0.0.0'|'::') HOST_IP="" ;;
            *) HOST_IP="$old_ip" ;;
        esac
    fi
    if [ -z "$DIR_EXPLICIT" ]; then
        local old_dir
        old_dir="$(docker inspect -f '{{range .Mounts}}{{if and (eq .Destination "/data") (eq .Type "bind")}}{{.Source}}{{end}}{{end}}' "$NAME" 2>/dev/null || true)"
        [ -n "$old_dir" ] && DIR="$old_dir"
    fi
    # 继承用户自定义的环境变量（代理、PUID/PGID、TZ、CDT_* 等），不丢失原有配置
    local env_line
    INHERITED_ENVS="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$NAME" 2>/dev/null || true)"
    if printf '%s\n' "$INHERITED_ENVS" | grep -qE '^(PUID|PGID)='; then
        HAS_CUSTOM_UID=1
    fi
}

public_ip() {
    local ip u
    for u in https://api.ipify.org https://ifconfig.me/ip https://ipinfo.io/ip; do
        ip="$(curl -fsS --max-time 4 "$u" 2>/dev/null)" || continue
        ip="$(printf '%s' "$ip" | tr -d '[:space:]')"
        case "$ip" in
            "" | *[!0-9.]*) continue ;;
            *.*.*.*) printf '%s\n' "$ip"; return 0 ;;
        esac
    done
    return 1
}

local_ip() {
    local out ip
    out="$(ip -4 route get 1.1.1.1 2>/dev/null)" || true
    ip="$(printf '%s\n' "$out" | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n1)"
    [ -n "$ip" ] || ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    printf '%s\n' "${ip:-127.0.0.1}"
}

show_url() {
    local pub lan
    pub="$(public_ip || true)"
    lan="$(local_ip)"
    say "内网：http://${lan}:${PORT}"
    if [ -n "$pub" ]; then
        say "公网：http://${pub}:${PORT}"
    fi
    URL_SHOWN=1
}

remove_project() {
    # 规范化路径（去掉尾部斜杠）防 /etc/ 绕过保护检查
    local clean_dir="$DIR"
    while [ "$clean_dir" != "/" ] && [ "${clean_dir%/}" != "$clean_dir" ]; do
        clean_dir="${clean_dir%/}"
    done
    case "$clean_dir" in
        "" | "/" | "/root" | "/home" | "/etc" | "/usr" | "/var" | "/opt" | "/bin" | "/boot")
            die "拒绝删除 $DIR：这不像项目数据目录，请用 DIR=/your/path 明确指定"
            ;;
    esac
    if command -v docker >/dev/null 2>&1; then
        local cur_img
        cur_img="$(docker inspect -f '{{.Config.Image}}' "$NAME" 2>/dev/null || true)"
        say "删除容器 $NAME"
        docker rm -f "$NAME" >/dev/null 2>&1 || true
        # 仅当最后一个 '/' 之后存在 ':' 才视为 tag（避免 localhost:5000/cdt 误截为 localhost）
        local img_ref repo tail_seg
        for img_ref in "$IMAGE" "$cur_img"; do
            [ -n "$img_ref" ] || continue
            case "$img_ref" in
                *@*) repo="${img_ref%@*}" ;;
                *)
                    tail_seg="${img_ref##*/}"
                    case "$tail_seg" in
                        *:*) repo="${img_ref%:*}" ;;
                        *) repo="$img_ref" ;;
                    esac
                    ;;
            esac
            say "删除镜像 $repo"
            docker rmi -f "$img_ref" >/dev/null 2>&1 || true
            docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null |
                { grep -F "${repo}:" || true; } |
                while read -r ref; do
                    docker rmi -f "$ref" >/dev/null 2>&1 || true
                done
        done
        # 删完自检：还留着就明确告警，别静默当成功
        local base_tail="${IMAGE##*/}"
        local base_repo="$IMAGE"
        case "$IMAGE" in
            *@*) base_repo="${IMAGE%@*}" ;;
            *) case "$base_tail" in *:*) base_repo="${IMAGE%:*}" ;; esac ;;
        esac
        left="$(docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null |
            { grep -F "${base_repo}:" || true; })"
        if [ -n "$left" ]; then
            warn "镜像没删干净，下次安装会命中本地缓存、不会重新下载："
            printf '%s\n' "$left" | sed 's/^/      /'
            warn "手动清理：docker rmi -f $(printf '%s' "$left" | tr '\n' ' ')"
        fi
    else
        say "没装 Docker，跳过容器和镜像"
    fi
    say "删除数据目录 $DIR"
    rm -rf "$DIR"
}

tty_ok() { (: < /dev/tty) 2>/dev/null; }

confirm_or_die() {
    [ "${CONFIRM:-}" = "yes" ] && return 0
    if tty_ok; then
        printf '确认请输入 yes：'
        answer=""
        read -r answer 2>/dev/null < /dev/tty || answer=""
        [ "$answer" = "yes" ] || die "已取消，什么都没删"
    else
        die "非交互环境：确认请加 CONFIRM=yes"
    fi
}

have_project() {
    command -v docker >/dev/null 2>&1 || return 1
    docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx "$NAME"
}

ask_action() {
    local choice=""
    printf '\n'
    say "检测到已安装 $NAME"
    show_url
    printf '\n'
    printf '  1) 检查更新（默认）\n  2) 卸载本项目：容器、镜像和数据一起删\n  3) 全部卸载：连 Docker 也一起卸\n'
    printf '请选择 [1-3]，10 秒不选默认 1：'
    if ! read -r -t 10 choice 2>/dev/null < /dev/tty; then
        choice=""
        printf '\n'
    fi
    case "$choice" in
        2)
            printf '\n'
            say "会删掉容器、镜像和数据目录 $DIR，删了没法恢复"
            confirm_or_die
            remove_project
            exit 0
            ;;
        3)
            uninstall_docker
            exit 0
            ;;
    esac
}

uninstall_docker() {
    printf '\n'
    say "接下来会卸载 Docker 引擎并删除 /var/lib/docker"
    say "本机所有容器、镜像、卷都会没，不只是本项目"
    say "本项目的数据目录 $DIR 也会一起删，删了没法恢复"
    confirm_or_die
    remove_project
    say "卸载 Docker 引擎"
    if command -v apt-get >/dev/null 2>&1; then
        apt-get purge -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
            docker-compose-plugin docker.io docker-doc docker-compose podman-docker containerd runc \
            >/dev/null 2>&1 || true
        apt-get autoremove -y >/dev/null 2>&1 || true
    elif command -v dnf >/dev/null 2>&1; then
        dnf remove -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
            docker-compose-plugin docker.io >/dev/null 2>&1 || true
    elif command -v yum >/dev/null 2>&1; then
        yum remove -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
            docker-compose-plugin docker.io >/dev/null 2>&1 || true
    else
        say "没认出包管理器，Docker 引擎需要手动卸"
    fi
    rm -rf /var/lib/docker /var/lib/containerd
    say "Docker 已卸载"
}

# 装/卸 Docker 和写数据目录都要 root
[ "$(id -u)" -eq 0 ] ||
    die "请用 root 运行：curl -fsSL <本脚本地址> | sudo bash"

if have_project; then
    inherit_container_config
fi

case "${UNINSTALL:-0}" in
    0) ;;
    1 | project | yes)
        say "卸载 CDT-Management"
        say "会删掉容器、镜像和数据目录 $DIR，删了没法恢复"
        confirm_or_die
        remove_project
        exit 0
        ;;
    docker | all)
        say "卸载 CDT-Management 和 Docker"
        uninstall_docker
        exit 0
        ;;
    *)
        die "UNINSTALL 只认 1 或 docker"
        ;;
esac

if have_project && tty_ok; then
    ask_action
fi

if ! command -v docker >/dev/null 2>&1; then
    if [ "${NO_DOCKER_INSTALL:-0}" = "1" ]; then
        die "没装 Docker。手动装：https://docs.docker.com/engine/install/"
    fi
    say "没检测到 Docker，开始自动安装（官方脚本）"
    curl -fsSL https://get.docker.com | sh ||
        die "Docker 自动安装失败。手动装：https://docs.docker.com/engine/install/"
    if command -v systemctl >/dev/null 2>&1; then
        systemctl enable --now docker >/dev/null 2>&1 || true
    fi
    command -v docker >/dev/null 2>&1 ||
        die "装完了但找不到 docker 命令，重开终端再跑一次。"
fi

docker info >/dev/null 2>&1 ||
    die "Docker 没在运行。先 systemctl start docker，再重跑。"

say "拉取镜像"
if ! docker pull "$IMAGE"; then
    warn "从 ghcr.io 拉取失败（国内网络常见），改用 Docker Hub 同名镜像"
    IMAGE="${DOCKERHUB_IMAGE:-beacherz/cdt-management:latest}"
    docker pull "$IMAGE" || die "镜像拉取失败。可以自己 build（见 README），或用 IMAGE=你的镜像地址 重跑。"
fi
LATEST="$(image_version)"
LATEST_REV="$(image_revision)"
LATEST_ID="$(image_id)"
OLD_IMG_ID=""

if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
    CUR="$(container_version)"
    CUR_REV="$(container_revision)"
    CUR_ID="$(container_image_id)"
    RUNNING="$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null || echo false)"
    CUR_TEXT="$(format_ver "$CUR")"
    LATEST_TEXT="$(format_ver "$LATEST")"
    if [ -n "$CUR_ID" ] && [ "$CUR_ID" = "$LATEST_ID" ] && [ "$RUNNING" = "true" ]; then
        say "已安装，当前版本 ${CUR_TEXT}，已是最新，容器不动"
        [ -n "${URL_SHOWN:-}" ] || show_url
        exit 0
    elif [ -n "$CUR_ID" ] && [ "$CUR_ID" = "$LATEST_ID" ]; then
        say "已安装，当前版本 ${CUR_TEXT} 未运行，重新启动"
    elif [ -n "$CUR" ] && [ "$CUR" = "$LATEST" ]; then
        CUR_REV_S="$(short "$CUR_REV")"
        LATEST_REV_S="$(short "$LATEST_REV")"
        if [ -n "$CUR_REV" ] && [ "$CUR_REV" != "unknown" ] && [ "$CUR_REV" != "<no value>" ] \
            && [ -n "$LATEST_REV" ] && [ "$LATEST_REV" != "unknown" ] && [ "$LATEST_REV" != "<no value>" ] \
            && [ "$CUR_REV_S" != "$LATEST_REV_S" ]; then
            say "检测到同版本镜像有变动（${LATEST_TEXT} · 构建 ${CUR_REV_S} → ${LATEST_REV_S}）"
        else
            say "检测到同版本镜像有变动（${LATEST_TEXT}）"
        fi
        if tty_ok; then
            confirm_same=""
            printf '是否更新到最新镜像？[Y/n]（10 秒不选默认更新）：'
            if ! read -r -t 10 confirm_same 2>/dev/null < /dev/tty; then
                confirm_same=""
                printf '\n'
            fi
            case "$confirm_same" in
                n|N|no|NO|No|否)
                    say "已取消，容器不动"
                    [ -n "${URL_SHOWN:-}" ] || show_url
                    exit 0
                    ;;
            esac
        fi
        say "开始更新"
        OLD_IMG_ID="$CUR_ID"
    else
        say "已安装：当前 ${CUR_TEXT} → 最新 ${LATEST_TEXT}，开始升级"
        OLD_IMG_ID="$CUR_ID"
    fi
    OLD_BACKUP_NAME="${NAME}-old-$$"
    docker stop "$NAME" >/dev/null 2>&1 || true
    docker rename "$NAME" "$OLD_BACKUP_NAME" >/dev/null
fi

say "数据目录：$DIR"
mkdir -p "$DIR"
# 若原容器未设置自定义 PUID/PGID，才把宿主机目录交给默认 10001:10001
if [ "$HAS_CUSTOM_UID" != "1" ]; then
    chown -R 10001:10001 "$DIR" 2>/dev/null ||
        warn "改不了 $DIR 的属主，交给容器自己处理；若仍报权限错误，手动执行：sudo chown -R 10001:10001 $DIR"
fi

PORT_BIND="${HOST_IP:+${HOST_IP}:}${PORT}:8080"
EXTRA_ENV_ARGS=()
HAS_TZ=0
HAS_DATA_DIR=0
if [ -n "$INHERITED_ENVS" ]; then
    while IFS= read -r env_item; do
        [ -n "$env_item" ] || continue
        case "$env_item" in
            PATH=*|HOME=*|HOSTNAME=*|LANG=*|GPG_KEY=*|PYTHON_*|PYTHONUNBUFFERED=*|PYTHONDONTWRITEBYTECODE=*|PIP_*|CDT_CHANNEL=*)
                continue
                ;;
            TZ=*) HAS_TZ=1; EXTRA_ENV_ARGS+=(-e "$env_item") ;;
            CDT_DATA_DIR=*) HAS_DATA_DIR=1; EXTRA_ENV_ARGS+=(-e "$env_item") ;;
            *) EXTRA_ENV_ARGS+=(-e "$env_item") ;;
        esac
    done <<EOF
$INHERITED_ENVS
EOF
fi
[ "$HAS_TZ" = "1" ] || EXTRA_ENV_ARGS+=(-e "TZ=Asia/Shanghai")
[ "$HAS_DATA_DIR" = "1" ] || EXTRA_ENV_ARGS+=(-e "CDT_DATA_DIR=/data")

say "启动容器"
if ! docker run -d --name "$NAME" --restart unless-stopped \
    --init \
    --log-opt max-size=10m --log-opt max-file=3 \
    -p "$PORT_BIND" \
    "${EXTRA_ENV_ARGS[@]}" \
    -v "${DIR}:/data" \
    "$IMAGE" >/dev/null; then
    if [ -n "${OLD_BACKUP_NAME:-}" ]; then
        warn "新容器启动失败，正在回滚恢复旧容器"
        docker rename "$OLD_BACKUP_NAME" "$NAME" >/dev/null 2>&1 || true
        docker start "$NAME" >/dev/null 2>&1 || true
    fi
    die "容器没起来。多半是端口 ${PORT} 被占用：换一个端口重跑，例如 PORT=18282"
fi
if [ -n "${OLD_BACKUP_NAME:-}" ]; then
    docker rm -f "$OLD_BACKUP_NAME" >/dev/null 2>&1 || true
fi

say "等待面板响应"
ready=0
for _ in $(seq 1 40); do
    # 走 --noproxy，免得宿主机设了 http_proxy 把本地探活也代理走
    if curl -fsS --noproxy '*' "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
        ready=1
        break
    fi
    sleep 1
done

if [ "$ready" = 1 ]; then
    if [ -n "$OLD_IMG_ID" ] && [ "$OLD_IMG_ID" != "$LATEST_ID" ]; then
        docker rmi "$OLD_IMG_ID" >/dev/null 2>&1 || true
    fi
    say "装好了，版本 $(format_ver "$LATEST")"
    show_url
    say "首次打开会引导设置管理员账号"
    say "重跑这条命令可以升级或卸载"
else
    say "容器已启动，但 40 秒内没等到响应。看日志：docker logs $NAME"
fi
