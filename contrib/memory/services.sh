#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
launcher="$HOME/.local/share/applications/aw-memory.desktop"
state="${AW_COACH_MEMORY_DIR:-$HOME/.local/state/aw-coach-memory-p1}"
case "${1:-}" in
  install|install-ai)
    project=$("$PWD/aw-coach" memory service-project)
    [[ "$project" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || exit 2
    ;;
esac
mkdir -p "$units" "$state"
remove_ai() {
    if [[ -f "$units/aw-memory-timeline-ai.timer" ]]; then
        systemctl --user disable --now aw-memory-timeline-ai.timer
        systemctl --user stop aw-memory-timeline-ai.service
        rm -f "$units"/aw-memory-timeline-ai.{timer,service}
        systemctl --user daemon-reload
    fi
}
case "$1" in
  install-ai)
    cat > "$units/aw-memory-timeline-ai.service" <<UNIT
[Unit]
Description=AW Coach timeline summaries with DeepSeek
After=aw-memory-sync.service
[Service]
Type=oneshot
WorkingDirectory=$PWD
Environment="AW_COACH_MEMORY_DIR=$state"
UMask=0077
NoNewPrivileges=yes
TimeoutStartSec=25min
ExecStart="$PWD/aw-coach" memory timeline-ai --project "$project" --days 7 --json
UNIT
    cat > "$units/aw-memory-timeline-ai.timer" <<UNIT
[Unit]
Description=AW Coach incremental timeline summaries every 30 minutes
[Timer]
OnCalendar=*-*-* *:03,33:00
Persistent=true
AccuracySec=5
[Install]
WantedBy=timers.target
UNIT
    systemctl --user daemon-reload
    systemctl --user enable --now aw-memory-timeline-ai.timer
    exit;;
  remove-ai) remove_ai; exit;;
  status) systemctl --user --no-pager status aw-memory-web.service aw-memory-sync.timer; exit;;
  remove)
    remove_ai
    rm -f "$launcher"
    systemctl --user disable --now aw-memory-web.service aw-memory-sync.timer
    systemctl --user stop aw-memory-sync.service
    rm -f "$units"/aw-memory-{web.service,sync.service,sync.timer}
    systemctl --user daemon-reload
    exit;;
  install) ;;
  *) exit 2;;
esac
if [[ $(systemctl --user show aw-memory-web.service -p Transient --value 2>/dev/null || :) == yes ]];then
    systemctl --user stop aw-memory-web.service
fi
domain=""
if [[ -r /usr/local/share/ca-certificates/awcoach-local.crt ]];then domain=--domain;fi
for service in web sync;do
    cat > "$units/aw-memory-$service.service" <<UNIT
[Unit]
Description=AW Coach memory $service
[Service]
WorkingDirectory=$PWD
Environment="AW_COACH_MEMORY_DIR=$state"
UMask=0077
NoNewPrivileges=yes
UNIT
done
cat >> "$units/aw-memory-web.service" <<UNIT
ExecStart="$PWD/aw-coach" memory web --project "$project" --port 5606 $domain
Restart=on-failure
RestartSec=5
[Install]
WantedBy=default.target
UNIT
cat >> "$units/aw-memory-sync.service" <<UNIT
Type=oneshot
TimeoutStartSec=10min
ExecStart="$PWD/aw-coach" memory refresh --project "$project" --json
UNIT
cat > "$units/aw-memory-sync.timer" <<UNIT
[Unit]
Description=AW Coach local evidence refresh
[Timer]
OnActiveSec=30
OnUnitActiveSec=15min
AccuracySec=5
[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable aw-memory-web.service aw-memory-sync.timer
systemctl --user restart aw-memory-web.service aw-memory-sync.timer

mkdir -p "$(dirname "$launcher")"
cat > "$launcher" <<DESKTOP
[Desktop Entry]
Type=Application
Name=AW Coach 工作台
Comment=打开本机个人研发工作时间线
Exec="$PWD/aw-coach" memory web --project "$project" --open $domain
Icon=office-calendar
Categories=Development;
Terminal=false
DESKTOP
