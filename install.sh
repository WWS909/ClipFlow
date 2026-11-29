#!/usr/bin/env bash
# =============================================================================
#  ShortsRelay — установка и управление / install and manage
#
#  Установка одной командой (Ubuntu/Debian, от root):
#    bash <(curl -fsSL https://raw.githubusercontent.com/WWS909/shortsrelay/main/install.sh)
#
#  Установщик спросит токен бота, твой Telegram ID и как открыть сервис
#  снаружи (временный адрес Cloudflare без домена, свой домен или уже
#  стоящий Caddy/nginx), поставит Docker и всё запустит.
#
#  Потом:  shortsrelay — меню (обновить, состояние, журнал, адрес, бэкап…)
#  Команды: install | update | status | logs | restart | address | backup | uninstall
#
#  Без вопросов / unattended:
#    bash install.sh install --token 123:ABC --owner 123456789 (--tunnel | --domain relay.example.com) --yes
# =============================================================================
set -Eeuo pipefail

GITHUB_REPO="${RELAY_GITHUB_REPO:-WWS909/shortsrelay}"
REPO_URL="https://github.com/$GITHUB_REPO.git"
BRANCH="${RELAY_BRANCH:-main}"
TG_API="${TG_API_BASE:-https://api.telegram.org}"
SYSTEMD_DIR="/etc/systemd/system"
UPDATER="shortsrelay-update"
BIN_LINK="/usr/local/bin/shortsrelay"
LOG="/var/log/shortsrelay-install.log"

_self=$(readlink -f "${BASH_SOURCE[0]:-}" 2>/dev/null || true)
if [ -n "${RELAY_DIR:-}" ]; then DIR=$RELAY_DIR
elif [ -n "$_self" ] && [ -f "$(dirname "$_self")/docker-compose.yml" ] && [ -f "$(dirname "$_self")/.env" ]; then DIR=$(dirname "$_self")
else DIR=/opt/shortsrelay; fi

TOKEN="" OWNER="" DOMAIN="" ADDR="" ASSUME_YES=0 FROM_APP=0 WHISPER="" TZ_SET=""
case "${LANG:-}" in en*) UI=en ;; *) UI=ru ;; esac
for a in "$@"; do case "$a" in --en) UI=en ;; --ru) UI=ru ;; esac; done

t() { if [ "$UI" = en ]; then printf '%s' "$2"; else printf '%s' "$1"; fi; }
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
  A=$'\e[38;5;154m' B=$'\e[1m' D=$'\e[2m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' N=$'\e[0m'
else A="" B="" D="" G="" Y="" R="" N=""; fi
ok()   { printf '  %s✓%s %s\n' "$G" "$N" "$*"; }
info() { printf '  %s·%s %s\n' "$D" "$N" "$*"; }
warn() { printf '  %s!%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '\n  %s✗ %s%s\n\n' "$R" "$*" "$N" >&2; exit 1; }
step() { printf '\n  %s%s%s  %s%s%s\n' "$A" "$1" "$N" "$B" "$2" "$N"; }
trap 'printf "\n  %s✗ %s %s. %s %s%s\n\n" "$R" "$(t "Остановилось на строке" "Stopped at line")" "$LINENO" "$(t "Подробности:" "Details:")" "$LOG" "$N" >&2' ERR

IN=/dev/tty
{ : < /dev/tty; } 2>/dev/null || IN=/dev/stdin
ask() {  # ask var "question" [default] [-s]
  local _v _q=$2 _d=${3:-}
  if [ -n "$_d" ]; then printf '  %s %s[%s]%s: ' "$_q" "$D" "$_d" "$N"; else printf '  %s: ' "$_q"; fi
  if [ "${4:-}" = -s ]; then IFS= read -rs _v < "$IN"; printf '\n'; else IFS= read -r _v < "$IN"; fi
  printf -v "$1" '%s' "${_v:-$_d}"
}

banner() {
  printf '\n%s   ┌─┐┬ ┬┌─┐┬─┐┌┬┐┌─┐  ┬─┐┌─┐┬  ┌─┐┬ ┬%s\n' "$A" "$N"
  printf '%s   └─┐├─┤│ │├┬┘ │ └─┐  ├┬┘├┤ │  ├─┤└┬┘%s\n' "$A" "$N"
  printf '%s   └─┘┴ ┴└─┘┴└─ ┴ └─┘  ┴└─└─┘┴─┘┴ ┴ ┴ %s  %s%s%s\n\n' "$A" "$N" "$D" "$(t "видео между YouTube и TikTok" "videos between YouTube and TikTok")" "$N"
}

compose() { (cd "$DIR" && docker compose "$@"); }
env_get() { grep -E "^$1=" "$DIR/.env" 2>/dev/null | tail -1 | cut -d= -f2- || true; }
set_env() {  # set_env KEY VALUE
  local k=$1 v=$2
  touch "$DIR/.env"
  if grep -qE "^$k=" "$DIR/.env"; then
    local tmp; tmp=$(mktemp)
    awk -v k="$k" -v v="$v" -F= 'BEGIN{OFS="="} $1==k {print k"="v; next} {print}' "$DIR/.env" > "$tmp" && cat "$tmp" > "$DIR/.env" && rm -f "$tmp"
  else printf '%s=%s\n' "$k" "$v" >> "$DIR/.env"; fi
}

need_root() { [ "$(id -u)" = 0 ] || die "$(t "Запусти от root (sudo -i)." "Run as root (sudo -i).")"; }

install_docker() {
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then ok "Docker $(docker --version | awk '{print $3}' | tr -d ,)"; return; fi
  info "$(t "Ставлю Docker…" "Installing Docker…")"
  curl -fsSL https://get.docker.com | sh >>"$LOG" 2>&1 || die "$(t "Docker не установился, см." "Docker did not install, see") $LOG"
  systemctl enable --now docker >>"$LOG" 2>&1 || true
  ok "Docker"
}

fetch_code() {
  command -v git >/dev/null 2>&1 || { apt-get update -qq >>"$LOG" 2>&1; apt-get install -y -qq git curl >>"$LOG" 2>&1; }
  if [ -d "$DIR/.git" ]; then
    git -C "$DIR" fetch -q origin "$BRANCH" >>"$LOG" 2>&1 && git -C "$DIR" reset -q --hard "origin/$BRANCH" >>"$LOG" 2>&1
  elif [ -f "$DIR/docker-compose.yml" ]; then
    info "$(t "Код уже на месте" "Code is already in place")"
  else
    git clone -q --depth 1 -b "$BRANCH" "$REPO_URL" "$DIR" >>"$LOG" 2>&1 || die "$(t "Не скачался код с GitHub" "Could not fetch the code from GitHub")"
  fi
  chmod +x "$DIR/install.sh"
  ok "$(t "Код" "Code"): $DIR ($(cat "$DIR/VERSION" 2>/dev/null || echo ?))"
}

check_token() {
  local res; res=$(curl -fsS --max-time 15 "$TG_API/bot$1/getMe" 2>/dev/null || true)
  printf '%s' "$res" | grep -q '"ok":true' || return 1
  printf '%s' "$res" | sed -n 's/.*"username":"\([^"]*\)".*/\1/p'
}

questions() {
  step "1/4" "$(t "Бот" "Bot")"
  local bot=""
  while :; do
    [ -n "$TOKEN" ] || ask TOKEN "$(t "Токен бота от @BotFather" "Bot token from @BotFather")"
    if bot=$(check_token "$TOKEN"); then ok "@$bot"; break; fi
    warn "$(t "Telegram не принял токен" "Telegram did not accept the token")"; TOKEN=""
    [ "$ASSUME_YES" = 1 ] && die "bad token"
  done
  step "2/4" "$(t "Владелец" "Owner")"
  info "$(t "Свой Telegram ID можно узнать у @userinfobot" "Get your Telegram ID from @userinfobot")"
  while ! [[ "$OWNER" =~ ^[0-9]{5,15}(,[0-9]{5,15})*$ ]]; do
    [ "$ASSUME_YES" = 1 ] && [ -n "$OWNER" ] && die "bad owner id"
    ask OWNER "$(t "Твой Telegram ID (несколько — через запятую)" "Your Telegram ID (several: comma-separated)")"
  done
  step "3/4" "$(t "Адрес" "Address")"
  if [ -z "$ADDR" ]; then
    printf '  1) %s\n  2) %s\n  3) %s\n' \
      "$(t "Временный адрес Cloudflare — домен не нужен (проще всего)" "A temporary Cloudflare address — no domain needed (easiest)")" \
      "$(t "Свой домен, порты 80/443 свободны" "My domain, ports 80/443 are free")" \
      "$(t "Свой домен, на сервере уже есть Caddy/nginx" "My domain, Caddy/nginx already runs on the server")"
    local c; ask c "$(t "Выбор" "Choice")" 1
    case "$c" in 2) ADDR=domain ;; 3) ADDR=proxy ;; *) ADDR=tunnel ;; esac
  fi
  if [ "$ADDR" != tunnel ] && [ -z "$DOMAIN" ]; then
    ask DOMAIN "$(t "Домен (A-запись уже указывает на этот сервер)" "Domain (its A record points to this server)")"
    DOMAIN=${DOMAIN#https://}; DOMAIN=${DOMAIN%%/*}
    [ -n "$DOMAIN" ] || die "$(t "Нужен домен" "A domain is needed")"
  fi
  step "4/4" "$(t "Дополнительно" "Extras")"
  [ -n "$TZ_SET" ] || ask TZ_SET "$(t "Часовой пояс расписания" "Schedule time zone")" "$(env_get TZ || true)"
  TZ_SET=${TZ_SET:-Europe/Moscow}
  if [ -z "$WHISPER" ]; then
    local w; ask w "$(t "Ставить субтитры (распознавание речи, +1 ГБ, нужно 2+ ГБ памяти)? y/N" "Install subtitles (speech recognition, +1 GB, needs 2+ GB RAM)? y/N")" n
    case "$w" in y|Y|д|Д) WHISPER=1 ;; *) WHISPER=0 ;; esac
  fi
}

write_env() {
  [ -f "$DIR/.env" ] || cp "$DIR/.env.example" "$DIR/.env"
  chmod 600 "$DIR/.env"
  set_env BOT_TOKEN "$TOKEN"
  set_env OWNER_IDS "$OWNER"
  [ -n "$(env_get SECRET_KEY)" ] || set_env SECRET_KEY "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  set_env TZ "$TZ_SET"
  set_env INSTALL_WHISPER "$WHISPER"
  set_env GITHUB_REPO "$GITHUB_REPO"
  case "$ADDR" in
    tunnel) set_env COMPOSE_PROFILES tunnel; set_env TUNNEL_METRICS_URL "http://tunnel:2000"; set_env PUBLIC_URL ""; set_env DOMAIN "" ;;
    domain) set_env COMPOSE_PROFILES caddy; set_env TUNNEL_METRICS_URL ""; set_env DOMAIN "$DOMAIN"; set_env PUBLIC_URL "https://$DOMAIN" ;;
    proxy)  set_env COMPOSE_PROFILES ""; set_env TUNNEL_METRICS_URL ""; set_env DOMAIN "$DOMAIN"; set_env PUBLIC_URL "https://$DOMAIN" ;;
  esac
  ok ".env"
}

tunnel_url() { compose logs --no-color tunnel 2>/dev/null | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1 || true; }

wait_healthy() {
  local port; port=$(env_get LOCAL_PORT); port=${port:-8090}
  for _ in $(seq 1 90); do
    curl -fsS --max-time 3 "http://127.0.0.1:$port/health" >/dev/null 2>&1 && return 0
    sleep 2
  done
  return 1
}

start_stack() {
  info "$(t "Собираю образ (первый раз 5–10 минут)…" "Building the image (5–10 minutes the first time)…")"
  compose build >>"$LOG" 2>&1 || die "$(t "Сборка не удалась, см." "Build failed, see") $LOG"
  compose up -d --remove-orphans >>"$LOG" 2>&1 || die "$(t "Не запустилось, см." "Did not start, see") $LOG"
  wait_healthy || die "$(t "Сервис не отвечает. Журнал: shortsrelay logs" "The service does not answer. Log: shortsrelay logs")"
  ok "$(t "Сервис запущен" "Service is up")"
}

install_updater() {
  cat > "$SYSTEMD_DIR/$UPDATER.path" <<EOF
[Unit]
Description=ShortsRelay: update requested from the app
[Path]
PathExists=$DIR/data/update.request
[Install]
WantedBy=multi-user.target
EOF
  cat > "$SYSTEMD_DIR/$UPDATER.service" <<EOF
[Unit]
Description=ShortsRelay: update from GitHub
[Service]
Type=oneshot
ExecStart=$DIR/install.sh update --from-app
EOF
  systemctl daemon-reload >>"$LOG" 2>&1 || true
  systemctl enable --now "$UPDATER.path" >>"$LOG" 2>&1 || true
  printf '{"installed": %s}\n' "$(date +%s)" > "$DIR/data/updater.json"
  ln -sf "$DIR/install.sh" "$BIN_LINK"
  ok "$(t "Команда shortsrelay и обновление из приложения" "The shortsrelay command and updating from the app")"
}

show_address() {
  local url bot
  if [ "$(env_get COMPOSE_PROFILES)" = tunnel ]; then
    for _ in $(seq 1 30); do url=$(tunnel_url); [ -n "$url" ] && break; sleep 2; done
  else url=$(env_get PUBLIC_URL); fi
  bot=$(check_token "$(env_get BOT_TOKEN)" || true)
  printf '\n  %s%s%s\n' "$B" "$(t "Готово" "Done")" "$N"
  [ -n "$url" ] && printf '  %-12s %s\n' "$(t "Адрес" "Address")" "$url"
  [ -n "$bot" ] && printf '  %-12s %s\n' "$(t "Бот" "Bot")" "https://t.me/$bot"
  printf '\n  %s\n  %s\n\n' "$(t "Открой бота, нажми «Старт» и кнопку ShortsRelay." "Open the bot, press Start and the ShortsRelay button.")" \
    "$(t "Меню управления: shortsrelay" "Management menu: shortsrelay")"
}

# ---------------------------------------------------------------- commands
cmd_install() {
  need_root; banner
  : > "$LOG"
  step "·" "$(t "Подготовка" "Preparing")"
  install_docker
  fetch_code
  [ -f "$DIR/.env" ] && { TOKEN=${TOKEN:-$(env_get BOT_TOKEN)}; OWNER=${OWNER:-$(env_get OWNER_IDS)}; }
  questions
  write_env
  mkdir -p "$DIR/data"
  step "·" "$(t "Запуск" "Starting")"
  start_stack
  install_updater
  show_address
}

status_file() { printf '{"state":"%s","from":"%s","to":"%s","at":%s,"reason":"%s"}\n' "$1" "$2" "$3" "$(date +%s)" "${4:-}" > "$DIR/data/update.status"; }

cmd_update() {
  need_root
  local from to backup
  from=$(cat "$DIR/VERSION" 2>/dev/null || echo 0.0.0)
  rm -f "$DIR/data/update.request"
  status_file running "$from" ""
  backup=$(cmd_backup quiet) || true
  info "$(t "Копия базы:" "Backup:") ${backup:-—}"
  local prev; prev=$(git -C "$DIR" rev-parse HEAD 2>/dev/null || true)
  if ! fetch_code >>"$LOG" 2>&1; then status_file failed "$from" "" "git"; die "git"; fi
  to=$(cat "$DIR/VERSION")
  if compose build >>"$LOG" 2>&1 && compose up -d --remove-orphans >>"$LOG" 2>&1 && wait_healthy; then
    status_file ok "$from" "$to"; ok "$from → $to"
  else
    warn "$(t "Новая версия не запустилась — возвращаю прежнюю" "The new version did not start — rolling back")"
    [ -n "$prev" ] && git -C "$DIR" reset -q --hard "$prev"
    compose build >>"$LOG" 2>&1 || true; compose up -d >>"$LOG" 2>&1 || true
    status_file failed "$from" "$to" "the new version did not answer"
    [ "$FROM_APP" = 1 ] || die "$(t "Обновление не удалось, см." "Update failed, see") $LOG"
  fi
}

cmd_backup() {
  local name
  name="$DIR/backups/relay-$(date +%Y%m%d-%H%M%S).tar.gz"
  mkdir -p "$DIR/backups"
  tar -czf "$name" -C "$DIR" .env data/relay.db data/sessions 2>/dev/null || tar -czf "$name" -C "$DIR" .env data/relay.db
  ls -1t "$DIR"/backups/relay-*.tar.gz 2>/dev/null | tail -n +8 | xargs -r rm -f
  [ "${1:-}" = quiet ] && { printf '%s' "$name"; return; }
  ok "$name"
}

cmd_address() {
  need_root
  ADDR="" DOMAIN=""
  TOKEN=$(env_get BOT_TOKEN) OWNER=$(env_get OWNER_IDS) TZ_SET=$(env_get TZ) WHISPER=$(env_get INSTALL_WHISPER)
  step "·" "$(t "Новый адрес" "New address")"
  printf '  1) Cloudflare\n  2) %s\n  3) %s\n' "$(t "Свой домен (Caddy)" "My domain (Caddy)")" "$(t "Свой домен через уже стоящий прокси" "My domain via an existing proxy")"
  local c; ask c "$(t "Выбор" "Choice")" 1
  case "$c" in 2) ADDR=domain ;; 3) ADDR=proxy ;; *) ADDR=tunnel ;; esac
  [ "$ADDR" = tunnel ] || ask DOMAIN "$(t "Домен" "Domain")"
  write_env
  compose up -d --remove-orphans >>"$LOG" 2>&1
  show_address
}

cmd_status() {
  compose ps
  printf '\n  %s %s\n' "$(t "Версия:" "Version:")" "$(cat "$DIR/VERSION" 2>/dev/null)"
  [ "$(env_get COMPOSE_PROFILES)" = tunnel ] && printf '  %s %s\n' "$(t "Адрес:" "Address:")" "$(tunnel_url)"
  df -h "$DIR" | tail -1 | awk '{print "  disk: "$4" free"}'
}

cmd_uninstall() {
  need_root
  local s; ask s "$(t "Удалить сервис и все данные? Напиши yes" "Remove the service and all data? Type yes")"
  [ "$s" = yes ] || exit 0
  compose down -v >>"$LOG" 2>&1 || true
  systemctl disable --now "$UPDATER.path" >/dev/null 2>&1 || true
  rm -f "$SYSTEMD_DIR/$UPDATER.path" "$SYSTEMD_DIR/$UPDATER.service" "$BIN_LINK"
  rm -rf "$DIR"
  ok "$(t "Удалено" "Removed")"
}

menu() {
  banner
  printf '  1) %s\n  2) %s\n  3) %s\n  4) %s\n  5) %s\n  6) %s\n  7) %s\n  0) %s\n' \
    "$(t "Состояние" "Status")" "$(t "Журнал" "Log")" "$(t "Обновить" "Update")" "$(t "Перезапустить" "Restart")" \
    "$(t "Сменить адрес" "Change address")" "$(t "Бэкап" "Backup")" "$(t "Удалить" "Uninstall")" "$(t "Выход" "Exit")"
  local c; ask c "$(t "Выбор" "Choice")" 1
  case "$c" in
    1) cmd_status ;; 2) compose logs --tail 200 -f app ;; 3) cmd_update ;; 4) compose restart && ok restart ;;
    5) cmd_address ;; 6) cmd_backup ;; 7) cmd_uninstall ;; *) exit 0 ;;
  esac
}

main() {
  local cmd=${1:-}
  [ $# -gt 0 ] && shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --token) TOKEN=$2; shift ;; --owner) OWNER=$2; shift ;; --domain) DOMAIN=$2; ADDR=domain; shift ;;
      --proxy-domain) DOMAIN=$2; ADDR=proxy; shift ;; --tunnel) ADDR=tunnel ;; --tz) TZ_SET=$2; shift ;;
      --whisper) WHISPER=1 ;; --no-whisper) WHISPER=0 ;; --yes|-y) ASSUME_YES=1 ;; --from-app) FROM_APP=1 ;;
      --en|--ru) ;; *) die "unknown option $1" ;;
    esac
    shift
  done
  if [ -z "$cmd" ]; then
    if [ -f "$DIR/.env" ] && [ -f "$DIR/docker-compose.yml" ]; then menu; else cmd_install; fi
    return
  fi
  case "$cmd" in
    install) cmd_install ;; update) cmd_update ;; status) cmd_status ;; logs) compose logs --tail 200 -f app ;;
    restart) compose restart ;; address) cmd_address ;; backup) cmd_backup ;; uninstall) cmd_uninstall ;;
    menu) menu ;; *) die "unknown command $cmd" ;;
  esac
}

main "$@"
