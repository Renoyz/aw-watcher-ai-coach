#!/bin/bash
set -eu
ca=/usr/local/share/ca-certificates/awcoach-local.crt
name="AW Coach Local HTTPS"
for db in ~/.pki/nssdb ~/.local/share/pki/nssdb ~/.mozilla/firefox/* ~/snap/firefox/common/.mozilla/firefox/*; do
    [[ -f $db/cert9.db ]] || continue
    if certutil -L -d "sql:$db" -n "$name" >/dev/null 2>&1; then
        if [[ $1 == remove ]]; then
            certutil -D -d "sql:$db" -n "$name"
            continue
        fi
        cmp <(certutil -L -d "sql:$db" -n "$name" -r) <(openssl x509 -in "$ca" -outform DER)
    elif [[ $1 == install ]]; then
        certutil -A -d "sql:$db" -n "$name" -t 'C,,' -i "$ca"
    fi
done
