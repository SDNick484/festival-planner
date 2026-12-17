#!/bin/sh
# The daily backup job of ha-deploy's release mode (deploy/app.toml, [[cron]] "backup").
#
# ha-deploy installs /etc/periodic/daily/<project id>-backup, which runs this script from
# /opt/festival-planner/current as the service user, with an empty environment apart from PATH. It
# takes the same backup as the crontab that `install.sh --with-cron` writes, with the release's own
# copy of scripts/backup.sh (that crontab names the old checkout's copy, which goes away once the
# old checkout is removed after adoption).
#
# The backup directory is not the deployer's to create: install.sh creates it (owned by festival,
# mode 700). When it is missing the job fails with the fix instead of writing somewhere else.
set -eu

data_dir=/var/lib/festival-planner
backup_dir=/var/backups/festival-planner

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)

if [ ! -d "$backup_dir" ]; then
    echo "backup: $backup_dir does not exist: as root, run" \
        "install -d -m 700 -o festival -g festival $backup_dir" \
        "(deploy/alpine/install.sh creates it)" >&2
    exit 1
fi
exec sh "$root/scripts/backup.sh" "$data_dir" "$backup_dir"
