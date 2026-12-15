#!/bin/sh
# Railway mounts the volume as root. Never initialize against a container layer.
set -eu
umask 077
ulimit -c 0
export PATH=/opt/erp/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
fail() {
    printf '%s\n' "$1" >&2
    exit 78
}

[ "$(id -u)" = 0 ] || fail 'The volume initializer must run as root.'
[ "$#" = 0 ] || fail 'Use the image entry point with no command override.'
[ "${RAILWAY_VOLUME_MOUNT_PATH:-}" = /data ] && [ ! -L /data ] && mountpoint -q /data \
    || fail 'Attach one persistent volume at /data.'
case "$(stat -f -c %T /data)" in
    tmpfs|ramfs) fail 'Persistent storage is required.' ;;
esac
export HOME=/data/Office
[ ! -L "$HOME" ] || fail 'Unsafe Office directory.'
if [ ! -e "$HOME" ]; then
    mkdir -m 0700 "$HOME"
    chown --no-dereference 18016:18016 "$HOME"
fi
[ -d "$HOME" ] && [ "$(stat -c '%u:%g:%a' "$HOME")" = 18016:18016:700 ] \
    || fail 'Check ownership and permissions on the existing Office directory.'
cd /srv/erp
exec setpriv --reuid=18016 --regid=18016 --clear-groups --no-new-privs \
    --bounding-set=-all --inh-caps=-all --ambient-caps=-all \
    /usr/bin/tini -s -- /opt/erp/bin/python -B -s -m scripts.cloud_server --pg-bin /usr/lib/postgresql/16/bin
