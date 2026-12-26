#!/bin/bash
# Run via pkexec. Only manages the loopback site and its dedicated certificate.
set -euo pipefail
umask 022
cd "$(dirname "$0")"
ca=/usr/local/share/ca-certificates/awcoach-local.crt
unit=/etc/systemd/system/awcoach-caddy.service
data=/var/lib/awcoach-caddy
if [[ $1 == remove ]]; then
    systemctl disable --now awcoach-caddy.service
    sed -i '/# awcoach-local$/d' /etc/hosts
    rm -f "$unit" "$ca" /etc/awcoach/Caddyfile /usr/local/lib/awcoach/caddy
    systemctl daemon-reload
    update-ca-certificates
    exit
fi
[[ $1 == install ]]
if grep -v '# awcoach-local$' /etc/hosts | grep -Eq '(^|[[:space:]])awcoach\.com([[:space:]]|$)'; then
    echo "Conflicting hosts entry"; exit 1
fi
if ! systemctl is-active --quiet awcoach-caddy.service && [[ -n $(ss -H -ltn '( sport = :80 or sport = :443 )') ]]; then
    echo "Port in use"; exit 1
fi
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cp "$2" "$stage/caddy.deb"
sha=$(sha256sum "$stage/caddy.deb" | cut -d' ' -f1)
apt-cache show caddy | grep -Fx "SHA256: $sha" >/dev/null
dpkg-deb -x "$stage/caddy.deb" "$stage/dist"
install -D -m755 "$stage/dist/usr/bin/caddy" /usr/local/lib/awcoach/caddy
install -D -m644 Caddyfile /etc/awcoach/Caddyfile
install -m644 awcoach-caddy.service "$unit"
systemctl daemon-reload
systemctl enable awcoach-caddy.service
systemctl restart awcoach-caddy.service
root="$data/caddy/pki/authorities/local/root.crt"
for i in {1..30}; do
    if [[ -r $root ]] && curl -fsS --noproxy '*' --resolve awcoach.com:80:127.0.0.1 http://awcoach.com/ >/dev/null 2>&1; then break; fi
    sleep .5
done
systemctl is-active --quiet awcoach-caddy.service
install -m644 "$root" "$ca"
update-ca-certificates
if ! grep -q '# awcoach-local$' /etc/hosts; then
    cp -a /etc/hosts /etc/awcoach/hosts.before
    printf '\n127.0.0.1 awcoach.com # awcoach-local\n::1 awcoach.com # awcoach-local\n' >> /etc/hosts
fi
