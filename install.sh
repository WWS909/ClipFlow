#!/usr/bin/env bash
# =============================================================================
#  ClipFlow — установка и управление / install and manage
#
#  Установка одной командой (Ubuntu/Debian, от root):
#    bash <(curl -fsSL https://raw.githubusercontent.com/WWS909/ClipFlow/main/install.sh)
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

GITHUB_REPO="${RELAY_GITHUB_REPO:-WWS909/ClipFlow}"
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
env_value() {
  local value
  value=$(env_get "$1")
  case "$value" in
    \"*\"|\'*\') value=${value:1:${#value}-2} ;;
  esac
  printf '%s' "$value"
}
# The systemd updater runs outside Compose. Keep its branch in sync with the app.
if [ -f "$DIR/.env" ]; then
  saved_branch=$(env_value GITHUB_BRANCH)
  saved_repo=$(env_value GITHUB_REPO)
  BRANCH=${RELAY_BRANCH:-${saved_branch:-$BRANCH}}
  GITHUB_REPO=${RELAY_GITHUB_REPO:-${saved_repo:-$GITHUB_REPO}}
fi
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
    # This function is also called from an if, where Bash suppresses errexit.
    git -C "$DIR" fetch -q origin "$BRANCH" >>"$LOG" 2>&1 || return 1
    git -C "$DIR" reset -q --hard FETCH_HEAD >>"$LOG" 2>&1 || return 1
  elif [ -f "$DIR/docker-compose.yml" ]; then
    info "$(t "Код уже на месте" "Code is already in place")"
  else
    git clone -q --depth 1 -b "$BRANCH" "$REPO_URL" "$DIR" >>"$LOG" 2>&1 || die "$(t "Не скачался код с GitHub" "Could not fetch the code from GitHub")"
  fi
  chmod +x "$DIR/install.sh" || return 1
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
  if [ "$ASSUME_YES" = 1 ]; then
    TZ_SET=${TZ_SET:-$(env_get TZ)}
    WHISPER=${WHISPER:-$(env_get INSTALL_WHISPER)}
    WHISPER=${WHISPER:-0}
  else
    [ -n "$TZ_SET" ] || ask TZ_SET "$(t "Часовой пояс расписания" "Schedule time zone")" "$(env_get TZ || true)"
  fi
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
  set_env GITHUB_BRANCH "$BRANCH"
  case "$ADDR" in
    tunnel) set_env COMPOSE_PROFILES tunnel; set_env TUNNEL_METRICS_URL "http://tunnel:2000"; set_env PUBLIC_URL ""; set_env DOMAIN "" ;;
    domain) set_env COMPOSE_PROFILES caddy; set_env TUNNEL_METRICS_URL ""; set_env DOMAIN "$DOMAIN"; set_env PUBLIC_URL "https://$DOMAIN" ;;
    proxy)  set_env COMPOSE_PROFILES ""; set_env TUNNEL_METRICS_URL ""; set_env DOMAIN "$DOMAIN"; set_env PUBLIC_URL "https://$DOMAIN" ;;
  esac
  ok ".env"
}

tunnel_url() { compose logs --no-color tunnel 2>/dev/null | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1 || true; }

wait_healthy() {
  local port response expected
  port=$(env_value LOCAL_PORT); port=${port:-8090}
  expected=$(cat "$DIR/VERSION") || return 1
  [[ $expected =~ ^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$ ]] || return 1
  for _ in $(seq 1 90); do
    if response=$(curl -fsS --max-time 3 "http://127.0.0.1:$port/health" 2>/dev/null); then
      response=${response//[[:space:]]/}
      [[ $response == *'"ok":true'* && $response == *"\"version\":\"$expected\""* ]] && return 0
    fi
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
Description=ClipFlow: update requested from the app
[Path]
PathExists=$DIR/data/update.request
[Install]
WantedBy=multi-user.target
EOF
  cat > "$SYSTEMD_DIR/$UPDATER.service" <<EOF
[Unit]
Description=ClipFlow: update from GitHub
[Service]
Type=oneshot
ExecStart="$DIR/install.sh" update --from-app
EOF
  ln -sf "$DIR/install.sh" "$BIN_LINK"
  if ! systemctl daemon-reload >>"$LOG" 2>&1 || ! systemctl enable --now "$UPDATER.path" >>"$LOG" 2>&1; then
    rm -f "$DIR/data/updater.json"
    warn "$(t "Обновление из приложения недоступно. Используй shortsrelay update." "In-app updates unavailable. Use shortsrelay update.")"
    return
  fi
  printf '{"installed": %s}\n' "$(date +%s)" > "$DIR/data/updater.json"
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
  printf '\n  %s\n  %s\n\n' "$(t "Открой бота, нажми «Старт» и кнопку ClipFlow." "Open the bot, press Start and the ClipFlow button.")" \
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

status_file() {
  local tmp
  tmp=$(mktemp "$DIR/data/.update-status.XXXXXXXX")
  printf '{"state":"%s","from":"%s","to":"%s","at":%s,"reason":"%s"}\n' "$1" "$2" "$3" "$(date +%s)" "${4:-}" > "$tmp"
  chmod 644 "$tmp"
  mv -f "$tmp" "$DIR/data/update.status"
}

cmd_update() {
  need_root
  local from to backup
  from=$(cat "$DIR/VERSION" 2>/dev/null || echo 0.0.0)
  [[ $from =~ ^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$ ]] || from=0.0.0
  status_file running "$from" ""
  rm -f "$DIR/data/update.request"
  if ! backup=$(cmd_backup quiet); then
    status_file failed "$from" "" "backup"
    die "$(t "Не удалось создать резервную копию. Код не изменён." "Backup failed. The installed code is unchanged.")"
  fi
  info "$(t "Резервная копия:" "Backup:") $backup"
  local prev; prev=$(git -C "$DIR" rev-parse HEAD 2>/dev/null || true)
  if ! fetch_code >>"$LOG" 2>&1; then status_file failed "$from" "" "git"; die "git"; fi
  to=$(cat "$DIR/VERSION" 2>/dev/null || true)
  if [[ $to =~ ^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$ ]] &&
      compose build >>"$LOG" 2>&1 && compose up -d --remove-orphans >>"$LOG" 2>&1 && wait_healthy; then
    status_file ok "$from" "$to"; ok "$from → $to"
  else
    warn "$(t "Новая версия не запустилась — возвращаю прежнюю" "The new version did not start — rolling back")"
    [[ $to =~ ^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}$ ]] || to=""
    if [ -n "$prev" ] && git -C "$DIR" reset -q --hard "$prev" >>"$LOG" 2>&1 &&
        compose build >>"$LOG" 2>&1 && compose up -d >>"$LOG" 2>&1 && wait_healthy; then
      status_file failed "$from" "$to" "previous version restored"
    else
      status_file failed "$from" "$to" "rollback not verified"
      die "$(t "Откат не подтверждён. Проверь shortsrelay status." "Rollback not verified. Check shortsrelay status.")"
    fi
    [ "$FROM_APP" = 1 ] || die "$(t "Обновление не удалось, см." "Update failed, see") $LOG"
  fi
}

sqlite_snapshot() {
  # A plain copy of a live SQLite database can miss committed WAL records.
  local file=$1 stage=$2
  local -a python
  if python3 -c 'import sqlite3' 2>/dev/null; then
    python=(python3 - "$DIR/$file" "$stage/$file")
  else
    python=(compose run --rm --no-deps -T --entrypoint python -v "$stage:/backup" app - "/app/$file" "/backup/$file")
  fi
  "${python[@]}" <<'PY'
from pathlib import Path
import sqlite3, sys
src, dst = map(Path, sys.argv[1:])
dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
with sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True) as source, sqlite3.connect(dst) as target:
    source.backup(target)
    if target.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise SystemExit("SQLite snapshot failed integrity check")
PY
}

cmd_backup() (
  umask 077
  local name stage url db suffix=""
  local -a files=(.env)
  mkdir -p "$DIR/backups" || return 1
  stage=$(mktemp -d "$DIR/backups/.snapshot.XXXXXXXX") || return 1
  trap 'rm -rf -- "$stage"' EXIT
  [ ! -d "$DIR/data/sessions" ] || files+=(data/sessions)
  [ ! -f "$DIR/data/.secret_key" ] || files+=(data/.secret_key)
  url=$(env_value DATABASE_URL)
  case "$url" in
    "") db=data/relay.db ;;
    sqlite:////app/data/*) db=${url#sqlite:////app/} ;;
    sqlite:///data/*) db=${url#sqlite:///} ;;
    sqlite:///./data/*) db=${url#sqlite:///./} ;;
    *)
      suffix=-config
      db=""
      warn "$(t "Внешняя БД не входит в архив. Сохрани её отдельно." "External database excluded. Back it up separately.")" >&2 ;;
  esac
  if [ -n "$db" ]; then
    db=${db%%\?*}
    [[ $db != *"/../"* && -f "$DIR/$db" ]] || return 1
    sqlite_snapshot "$db" "$stage" || return 1
    files+=(-C "$stage" "$db")
  fi
  name="$DIR/backups/relay-$(date +%Y%m%d-%H%M%S-%N)$suffix.tar.gz"
  tar -czf "$stage/archive.tar.gz" -C "$DIR" "${files[@]}" || return 1
  tar -tzf "$stage/archive.tar.gz" >/dev/null || return 1
  mv "$stage/archive.tar.gz" "$name" || return 1
  find "$DIR/backups" -maxdepth 1 -type f -name 'relay-*.tar.gz' -print0 |
    sort -zr | tail -z -n +8 | xargs -0r rm -f --
  [ "${1:-}" = quiet ] && { printf '%s' "$name"; return; }
  ok "$name"
)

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
