#!/bin/bash
# Раз в минуту (таймер mexcdump-update): новый коммит в main на GitHub → обновить код и перезапустить бота.
# Файл deploy/vps_enabled в репозитории решает, работает ли бот на этом сервере: "on" — запущен,
# иначе остановлен (чтобы бот не работал одновременно здесь и на Render).
set -u
# Всё в функции: bash разбирает её целиком до запуска, и git reset, меняющий этот файл, не ломает проход.
main() {
  APP=/opt/mexcdump
  U=mexcdump
  BOT=mexcdump-bot
  UNITS="mexcdump-bot.service mexcdump-update.service mexcdump-update.timer"
  cd "$APP" || return 1
  # setpriv, а не sudo: sudo пишет в журнал по три строки PAM на каждый вызов, раз в минуту.
  as_user() { env HOME="/home/$U" setpriv --reuid="$U" --regid="$U" --init-groups "$@"; }
  g() { as_user git -C "$APP" "$@"; }
  old=$(g rev-parse HEAD)
  g fetch -q origin main || { echo "git fetch не удался"; return 0; }
  new=$(g rev-parse origin/main)
  changed=""
  if [ "$old" != "$new" ]; then
    files=$(g diff --name-only "$old" "$new")
    g reset -q --hard origin/main
    if echo "$files" | grep -qx 'requirements.txt'; then
      as_user "$APP/venv/bin/pip" install -q -r "$APP/requirements.txt" || echo "pip install не удался"
    fi
    if echo "$files" | grep -q '^deploy/mexcdump-'; then
      for u in $UNITS; do install -m 644 "$APP/deploy/$u" /etc/systemd/system/; done
      systemctl daemon-reload
    fi
    echo "код обновлён: ${old:0:7} → ${new:0:7}"
    # Перезапуск сбрасывает историю цен (окно и час набираются заново), поэтому
    # перезапускаем только когда менялось то, что бот реально выполняет.
    if echo "$files" | grep -Ev '^tests_smoke\.py$' | grep -Eq '^[^/]+\.py$|^requirements\.txt$|^deploy/mexcdump-bot\.service$'; then
      changed=1
    else
      echo "код бота не менялся — без перезапуска"
    fi
  fi
  want=$(tr -d ' \r\n' < "$APP/deploy/vps_enabled" 2>/dev/null)
  if [ "$want" = "on" ]; then
    if [ ! -s "$APP/.env" ]; then
      echo "vps_enabled=on, но нет $APP/.env с ключами — бот не запускаю (перезапусти setup_vps.sh)"
      return 0
    fi
    systemctl is-enabled -q "$BOT" || systemctl enable -q "$BOT"
    if ! systemctl is-active -q "$BOT"; then
      systemctl start "$BOT" && echo "бот запущен"
    elif [ -n "$changed" ]; then
      systemctl restart "$BOT" && echo "бот перезапущен на ${new:0:7}"
    fi
  else
    if systemctl is-active -q "$BOT"; then systemctl stop "$BOT" && echo "бот остановлен (vps_enabled != on)"; fi
    if systemctl is-enabled -q "$BOT" 2>/dev/null; then systemctl disable -q "$BOT"; fi
  fi
}
main "$@"
exit 0
