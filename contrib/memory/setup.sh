#!/bin/bash
# Run as the desktop user. Only the site setup requires administrator authentication.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
bin="$PWD/contrib/memory"
case "${1:-status}" in
    install)
        AW_COACH_PROJECT=$("$PWD/aw-coach" memory service-project)
        export AW_COACH_PROJECT
        for tool in pkexec certutil apt-get curl; do command -v "$tool" >/dev/null; done
        tmp=$(mktemp -d)
        trap 'rm -rf "$tmp"' EXIT
        (cd "$tmp" && apt-get download caddy)
        pkexec "$bin/domain.sh" install "$tmp"/caddy*.deb
        "$bin/trust.sh" install
        "$bin/services.sh" install
        ;;
    status)
        "$bin/services.sh" status
        systemctl is-active awcoach-caddy.service
        getent ahosts awcoach.com
        curl --max-time 5 --noproxy '*' --resolve awcoach.com:443:127.0.0.1 -sS \
          -o /dev/null -w 'Local HTTPS HTTP %{http_code} (401 expected without a session)\n' https://awcoach.com/
        ;;
    remove)
        "$bin/services.sh" remove
        "$bin/trust.sh" remove
        pkexec "$bin/domain.sh" remove
        ;;
    *) echo 'Use install, status or remove' >&2; exit 2;;
esac
