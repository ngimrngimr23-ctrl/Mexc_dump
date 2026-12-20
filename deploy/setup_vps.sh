#!/bin/bash
# Установка бота Mexc_dump (mexcdump) на VPS рядом с htx-mexc. Запуск на сервере:
#   curl -fsSL https://raw.githubusercontent.com/ngimrngimr23-ctrl/Mexc_dump/main/deploy/setup_vps.sh -o setup_mexcdump.sh && sudo bash setup_mexcdump.sh
# Если в аккаунте Render несколько сервисов этого бота — можно указать нужный: sudo bash setup_mexcdump.sh <имя или id>
# Ключи бота разбросаны по двум аккаунтам Render — докачать из второго: sudo bash setup_mexcdump.sh --merge [<имя>]
# Заменить токен бота (после /revoke в @BotFather):                     sudo bash setup_mexcdump.sh --token
#
# Что делает: кладёт код в /opt/mexcdump (свой пользователь mexcdump, свой venv), забирает ключи бота из
# Render API (ключ Render вводится здесь, в чат его слать не надо), ставит автообновление с GitHub раз в минуту.
# Бота НЕ запускает: его включает файл deploy/vps_enabled = on в репозитории (после остановки на Render).
# НЕ трогает: htx-mexc, службы htx-*, Caddy, /etc/htx-ops, ufw. Страница логов htx уже отдаёт журналы
# служб mexcdump-bot / mexcdump-update и статус /opt/mexcdump.
#
# Единственный вопрос (Render API key) задаётся в первые секунды. Дальше установка идёт фоном как служба
# systemd mexcdump-setup-update: веб-консоль можно закрыть, установка не прервётся. Запуск повторно безопасен.
set -euo pipefail
NAME=mexcdump
REPO=https://github.com/ngimrngimr23-ctrl/Mexc_dump.git
REPO_MATCH=ngimrngimr23-ctrl/mexc_dump
APP=/opt/$NAME
U=$NAME
UNITS="$NAME-bot.service $NAME-update.service $NAME-update.timer"
SETUP_UNIT=$NAME-setup-update          # имя под шаблон страницы логов (*-update) — лог установки виден удалённо
ENV_TMP=/root/.$NAME-env.tmp
SELF_COPY=/usr/local/lib/$NAME-setup.sh

[ "$(id -u)" = 0 ] || { echo "Запусти через sudo: sudo bash $0"; exit 1; }

# setpriv, а не sudo: sudo пишет в журнал по три строки PAM на каждый вызов.
as_user() { env HOME="/home/$U" setpriv --reuid="$U" --regid="$U" --init-groups "$@"; }

# ---------------------------------------------------------------- ключи из Render
fetch_render_env() {
  RENDER_KEY="$1" python3 - "${2:-}" "$REPO_MATCH" <<'PY'
import json, os, sys, urllib.error, urllib.request
key, want, match = os.environ["RENDER_KEY"], sys.argv[1].strip(), sys.argv[2]

def get(path, soft=False):
    api = os.environ.get("RENDER_API", "https://api.render.com/v1")   # переопределяется только в тестах
    req = urllib.request.Request(api + path,
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if soft:
            return None
        if e.code == 401:
            sys.exit("!! Render ответил 401: ключ не подходит. Нужен API key того аккаунта, где сервис бота.")
        sys.exit(f"!! Render API ответил HTTP {e.code}")
    except Exception as e:
        sys.exit(f"!! Render API недоступен: {e}")

def paged(path, soft=False):
    out, cursor = [], None
    while True:
        rows = get(f"{path}?limit=100" + (f"&cursor={cursor}" if cursor else ""), soft)
        if rows is None:
            return None
        out += rows
        if len(rows) < 100:
            return out
        cursor = rows[-1]["cursor"]

services = [r["service"] for r in paged("/services")]
if want:
    cands = [s for s in services if want in (s.get("id"), s.get("name"))]
else:
    cands = [s for s in services if match in (s.get("repo") or "").lower()]
if not cands:
    names = ", ".join(sorted(s.get("name", "?") for s in services)) or "ни одного"
    sys.exit(f"!! Не нашёл сервис бота (репозиторий {match}). Сервисы в этом аккаунте: {names}.\n"
             f"   Запусти заново с именем нужного: sudo bash setup_mexcdump.sh <имя>")

# Переменные из Environment Groups запрос переменных сервиса НЕ возвращает — их читаем отдельно.
raw_groups = paged("/env-groups", soft=True)
groups = [r.get("envGroup") or r for r in (raw_groups or [])]
group_env = {}

def vars_of_group(g):
    if g["id"] not in group_env:
        full = get(f"/env-groups/{g['id']}", soft=True) or {}
        group_env[g["id"]] = ({v["key"]: v["value"] for v in full["envVars"]}
                              if "envVars" in full else None)
    return group_env[g["id"]]

def names(d):
    return ", ".join(sorted(d)) or "нет"

# Если сервисов этого бота несколько — берём тот, где ключей больше всего (с юзерботом халяль-проверки,
# с токеном бота), при равенстве — последний изменённый.
best = None
for s in cands:
    env = {}
    for g in groups:
        if any(link.get("id") == s["id"] for link in g.get("serviceLinks") or []):
            gv = vars_of_group(g)
            if gv is None:
                print(f"    !! нет прав читать группу {g.get('name')}", file=sys.stderr)
                continue
            print(f"    группа {g.get('name')}: {names(gv)}", file=sys.stderr)
            env.update(gv)
    own = {r["envVar"]["key"]: r["envVar"]["value"] for r in paged(f"/services/{s['id']}/env-vars")}
    env.update(own)                      # у Render своё значение сервиса главнее группы
    score = ("TG_SESSION" in env, "BOT_TOKEN" in env, len(env), s.get("updatedAt", ""))
    print(f"  сервис на Render: {s.get('name')} ({s.get('id')}), {s.get('suspended')}: {names(own)}",
          file=sys.stderr)
    if best is None or score > best[0]:
        best = (score, s, env)
_, svc, env = best
if "TG_SESSION" not in env:
    print("  !! TG_SESSION (юзербот халяль-проверки) не найден у этого сервиса.", file=sys.stderr)
    for g in groups:
        gv = vars_of_group(g)
        links = ", ".join(link.get("name", "?") for link in g.get("serviceLinks") or []) or "ни с чем"
        print(f"     группа {g.get('name')} (связана: {links}): "
              f"{names(gv) if gv is not None else 'нет прав читать'}", file=sys.stderr)
    if raw_groups is None:
        print("     группы окружения прочитать не удалось (нет прав у ключа?)", file=sys.stderr)
    elif not groups:
        print("     групп окружения в этом аккаунте нет", file=sys.stderr)
for k in ("PYTHON_VERSION", "PORT", "STATE_FILE"):   # настройки Render / задаются на сервере сами
    env.pop(k, None)
for k, v in env.items():
    v = v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    print(f'{k}="{v}"')
print(f"  беру ключи из: {svc.get('name')} — {len(env)} шт.: {', '.join(sorted(env))}", file=sys.stderr)
if "BOT_TOKEN" not in env:
    print("  !! В сервисе нет BOT_TOKEN — бот не запустится как надо, напиши Claude", file=sys.stderr)
PY
}

# ---------------------------------------------------------------- этап 1: вопросы (секунды)
follow() {
  journalctl -u "$SETUP_UNIT" -f -o cat --since "@$1" &
  local jp=$!
  sleep 2
  while case "$(systemctl show -p ActiveState --value "$SETUP_UNIT" 2>/dev/null)" in
          active|activating|deactivating) true ;; *) false ;; esac; do
    sleep 2
  done
  sleep 1
  kill "$jp" 2>/dev/null || true
}

stage1() {
  echo "== Установка $NAME"
  if systemctl is-active -q "$SETUP_UNIT" 2>/dev/null; then
    echo "  установка уже идёт — показываю её ход"
    follow "$(date +%s -d '-10 min')"
    return
  fi
  if [ -s "$APP/.env" ]; then
    echo "  ключи уже есть ($APP/.env) — Render не спрашиваю"
  else
    printf "Вставь Render API key (символы не отображаются) и нажми Enter: "
    read -rs RKEY < /dev/tty; echo
    [ -n "$RKEY" ] || { echo "Пустой ключ — выхожу"; exit 1; }
    ( umask 077; : > "$ENV_TMP" )
    if ! fetch_render_env "$RKEY" "${1:-}" > "$ENV_TMP"; then
      unset RKEY; rm -f "$ENV_TMP"; exit 1
    fi
    unset RKEY
  fi
  install -m 700 "$(readlink -f "$0")" "$SELF_COPY"
  systemctl reset-failed "$SETUP_UNIT" 2>/dev/null || true
  local start; start=$(date +%s)
  systemd-run --unit="$SETUP_UNIT" --collect --quiet /bin/bash "$SELF_COPY" --stage2
  echo "  вопросов больше не будет: установка идёт на сервере сама, консоль можно закрыть"
  follow "$start"
}

# ---------------------------------------------------------------- докачать ключи из другого аккаунта Render
merge_env() {
  [ -s "$APP/.env" ] || { echo "Ключей ещё нет — сначала обычная установка: sudo bash $0"; exit 1; }
  echo "== Добавляю ключи из другого аккаунта Render в $APP/.env"
  printf "Вставь Render API key второго аккаунта (символы не отображаются) и нажми Enter: "
  read -rs RKEY < /dev/tty; echo
  [ -n "$RKEY" ] || { echo "Пустой ключ — выхожу"; exit 1; }
  local tmp=/root/.$NAME-merge.tmp
  ( umask 077; : > "$tmp" )
  if ! fetch_render_env "$RKEY" "${1:-}" > "$tmp"; then
    unset RKEY; rm -f "$tmp"; exit 1
  fi
  unset RKEY
  # Значения из этого аккаунта главнее: там живая копия бота. PORT остаётся серверный.
  python3 - "$APP/.env" "$tmp" <<'PY'
import os, sys
cur_path, new_path = sys.argv[1], sys.argv[2]

def read(path):
    out = {}
    for line in open(path, encoding="utf-8"):
        line = line.rstrip("\n")
        if "=" in line and not line.startswith("#"):
            out[line.split("=", 1)[0]] = line
    return out

cur, new = read(cur_path), read(new_path)
added = sorted(k for k in new if k not in cur)
updated = sorted(k for k in new if k in cur and k != "PORT" and new[k] != cur[k])
for k, line in new.items():
    if k != "PORT":
        cur[k] = line
tmp = cur_path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write("\n".join(cur.values()) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, cur_path)
print("  добавлены: " + (", ".join(added) or "ничего"))
print("  обновлены: " + (", ".join(updated) or "ничего"))
PY
  rm -f "$tmp"
  chown "$U:$U" "$APP/.env"; chmod 600 "$APP/.env"
  echo "  теперь переменные: $(cut -d= -f1 "$APP/.env" | sort | tr '\n' ' ')"
  if systemctl is-active -q "$NAME-bot"; then
    systemctl restart "$NAME-bot" && echo "  бот перезапущен с новыми ключами"
  else
    echo "  бот пока не запущен (deploy/vps_enabled = $(tr -d ' \r\n' < "$APP/deploy/vps_enabled"))"
  fi
  echo "== ГОТОВО. Пришли Claude строки «добавлены / обновлены / теперь переменные» (секретов в них нет)."
}

# ---------------------------------------------------------------- замена токена бота
set_token() {
  [ -s "$APP/.env" ] || { echo "Ключей ещё нет — сначала обычная установка: sudo bash $0"; exit 1; }
  printf "Вставь НОВЫЙ токен бота от @BotFather (символы не отображаются) и нажми Enter: "
  read -rs TOKEN < /dev/tty; echo
  TOKEN=$(printf '%s' "$TOKEN" | tr -d ' \r\n')
  [ -n "$TOKEN" ] || { echo "Пустой токен — выхожу"; exit 1; }
  # Проверяем у Telegram, что токен рабочий, — до того как трогать .env.
  if ! NEW_TOKEN="$TOKEN" python3 - <<'PY'
import json, os, sys, urllib.request
t = os.environ["NEW_TOKEN"]
try:
    with urllib.request.urlopen(f"https://api.telegram.org/bot{t}/getMe", timeout=20) as r:
        me = json.load(r)["result"]
    print(f"  токен рабочий: @{me['username']} (id {me['id']})")
except Exception as e:
    code = getattr(e, "code", "")
    sys.exit(f"!! Telegram не принял токен ({code or type(e).__name__}) — .env не менял")
PY
  then unset TOKEN; exit 1; fi
  NEW_TOKEN="$TOKEN" python3 - "$APP/.env" <<'PY'
import os, sys
path, tok = sys.argv[1], os.environ["NEW_TOKEN"]
lines = [l for l in open(path, encoding="utf-8").read().splitlines() if not l.startswith("BOT_TOKEN=")]
lines.append('BOT_TOKEN="%s"' % tok.replace("\\", "\\\\").replace('"', '\\"'))
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PY
  unset TOKEN
  chown "$U:$U" "$APP/.env"; chmod 600 "$APP/.env"
  echo "  новый токен записан в $APP/.env"
  if systemctl is-active -q "$NAME-bot" || [ "$(tr -d ' \r\n' < "$APP/deploy/vps_enabled")" = "on" ]; then
    systemctl restart "$NAME-bot" && echo "  бот перезапущен с новым токеном"
  fi
  echo "== ГОТОВО. Напиши Claude «токен заменён»."
}

# ---------------------------------------------------------------- этап 2: установка (фоном, без вопросов)
port_busy() { ss -ltnH "( sport = :$1 )" 2>/dev/null | grep -q .; }
check() {
  local code
  code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$2" 2>/dev/null || true)
  printf '  %-12s HTTP %s\n' "$1" "${code:-000}"
}

stage2() {
  export DEBIAN_FRONTEND=noninteractive
  echo "== 1/6 Пакеты"
  local need="" p
  for p in python3-venv python3-pip git curl; do dpkg -s "$p" >/dev/null 2>&1 || need="$need $p"; done
  if [ -n "$need" ]; then apt-get update -q; apt-get install -y -q $need < /dev/null; else echo "  всё уже стоит"; fi

  echo "== 2/6 Код бота"
  id "$U" >/dev/null 2>&1 || useradd --system --create-home --home-dir "/home/$U" --shell /usr/sbin/nologin "$U"
  if [ -d "$APP/.git" ]; then
    chown -R "$U:$U" "$APP"
    as_user git -C "$APP" fetch -q origin main
    as_user git -C "$APP" reset -q --hard origin/main
  else
    if [ -d "$APP" ] && [ -n "$(ls -A "$APP")" ]; then
      echo "!! $APP уже есть и это не клон репозитория — не трогаю, напиши Claude"; exit 1
    fi
    install -d -o "$U" -g "$U" "$APP"
    as_user git clone -q "$REPO" "$APP"
  fi
  echo "  код: $(as_user git -C "$APP" log -1 --format='%h %s')"

  echo "== 3/6 Python-окружение"
  [ -x "$APP/venv/bin/python" ] || as_user python3 -m venv "$APP/venv"
  as_user "$APP/venv/bin/pip" install -q --upgrade pip setuptools wheel < /dev/null
  as_user "$APP/venv/bin/pip" install -q -r "$APP/requirements.txt" < /dev/null
  echo "  $("$APP/venv/bin/python" --version), зависимости стоят"

  echo "== 4/6 Ключи бота"
  if [ -s "$ENV_TMP" ]; then mv "$ENV_TMP" "$APP/.env"; fi
  [ -s "$APP/.env" ] || { echo "!! Нет ключей ($APP/.env) — запусти установку заново"; exit 1; }
  # Порт веб-сервера бота: 10000 занят htx-mexc — берём первый свободный с 10001.
  local port
  port=$(grep -E '^PORT=' "$APP/.env" | tail -1 | cut -d= -f2- | tr -d '"' || true)
  if [ -z "$port" ] || [ "$port" = "10000" ]; then
    port=10001
    while port_busy "$port"; do port=$((port + 1)); done
    sed -i '/^PORT=/d' "$APP/.env"
    echo "PORT=\"$port\"" >> "$APP/.env"
  fi
  sed -i '/^STATE_FILE=/d' "$APP/.env"   # состояние — в /var/lib/mexcdump (задано в службе)
  chown "$U:$U" "$APP/.env"; chmod 600 "$APP/.env"
  echo "  переменные: $(cut -d= -f1 "$APP/.env" | sort | tr '\n' ' ')"
  echo "  порт веб-сервера бота: $port"

  echo "== 5/6 Службы"
  local u
  for u in $UNITS; do install -m 644 "$APP/deploy/$u" /etc/systemd/system/; done
  systemctl daemon-reload
  systemctl enable -q --now "$NAME-update.timer"
  echo "  автообновление с GitHub: раз в минуту"
  echo "  deploy/vps_enabled = $(tr -d ' \r\n' < "$APP/deploy/vps_enabled")"

  echo "== 6/6 Доступ с этого сервера"
  check MEXC https://api.mexc.com/api/v3/ping
  check Telegram https://api.telegram.org/
  check CoinGecko https://api.coingecko.com/api/v3/ping
  check GitHub https://api.github.com/
  local up
  up=$(grep -E '^UPSTASH_REDIS_REST_URL=' "$APP/.env" | cut -d= -f2- | tr -d '"' || true)
  if [ -n "$up" ]; then check Upstash "$up"; else echo "  Upstash     не настроен — ЧС и настройки будут жить в файле на сервере"; fi
  if timeout 5 bash -c '</dev/tcp/149.154.167.51/443' 2>/dev/null; then
    echo "  Telegram MTProto (юзербот халяль-проверки): ок"
  else
    echo "  Telegram MTProto (юзербот халяль-проверки): НЕТ соединения"
  fi

  echo
  echo "================ ГОТОВО ================"
  echo "Бот пока НЕ запущен. Останови его на Render (Settings → Suspend Service) и напиши Claude «остановил»."
  echo "Пришли Claude строки выше (секретов в них нет): список переменных и проверки доступа."
}

case "${1:-}" in
  --stage2) stage2 ;;
  --merge) merge_env "${2:-}" ;;
  --token) set_token ;;
  *) stage1 "${1:-}" ;;
esac
