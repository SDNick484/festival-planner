#!/bin/sh
# CI: rehearse ha-deploy's release mode against this repo, with the real deployer, in a throwaway
# Alpine container of the deploy host's release (the CI `release` job):
#
#   docker run --rm --init -v "$PWD:/src:ro" "$ALPINE_IMAGE" sh /src/deploy/release/rehearse.sh
#
# /src must be a git checkout: the rehearsal tests the commit that is checked out (HEAD), not
# uncommitted changes. It installs ha-deploy (pinned below), installs Festival Planner the plain way
# (install.sh --with-cron) with the example settings, starts both services, writes a marker into the
# secrets file (/etc/conf.d/festival-planner, which also gets an FP_ROOT line naming the old
# checkout, as an adopted host may have), into the settings (/etc/festival-planner/config.toml),
# and into the data (/var/lib/festival-planner), and then:
#   1. adopts it into release mode at the commit under test (A): `ha-deploy manifest-check` passes
#      with and without --project, the build runs as deploy-build, both services restart from
#      /opt/festival-planner/current as festival, /healthz reports A, the worker logs that it
#      started, and all three markers survive
#   2. deploys a second commit (B) and sees /healthz report B, and both services run B
#   3. deploys a commit whose web service cannot start (C) and sees the deployer put B back by
#      itself: /healthz reports B, both services run B, and C is marked bad
#   4. removes what the plain install left in /opt/festival-planner beside releases/ and current
#      (.venv included) and checks that both services restart, check.sh passes, and the backup job
#      writes a backup as festival (and fails with the fix when the backup directory is missing)
# Prints "ALL OK" last; on a failure it dumps the deployer's job logs, the service logs, and the
# state file. What it cannot show: OpenRC as PID 1, the real network, the real settings and data,
# and whether the host's Alpine release packages everything in apk_packages.
set -eu

# The ha-deploy commit this was written against (docs/contract.md, schema 1). Bump it with the contract.
HA_DEPLOY_REPO=https://github.com/SDNick484/ha-deploy
HA_DEPLOY_SHA=6506e141c1c964bdfbd9c1c831830609f5f2e29e

ID=festival
WEB=festival-planner-web
WORKER=festival-planner-worker
SVC_USER=festival
DEST=/opt/festival-planner
CONF=/etc/conf.d/festival-planner
SETTINGS=/etc/festival-planner/config.toml
DATA=/var/lib/festival-planner
BACKUPS=/var/backups/festival-planner
LOGS=/var/log/festival-planner
HEALTH=http://127.0.0.1:8000/healthz
CHECKOUT=/srv/apps/festival-planner
ORIGIN=/srv/origin/festival-planner.git
WORK=/srv/origin/work
STATE=/var/lib/ha-deploy-status/$ID.json
CRON=/etc/periodic/daily/$ID-backup
# The CI checks a deploy waits for: every job of .github/workflows/ci.yml, as GitHub names them.
CHECKS="lint,test (3.12),test (3.13),ui,leak-check,gitleaks,docker,alpine,release"

step() { printf '\n==== %s\n' "$*"; }
dump() {
	# The two newest job logs (their names start with a timestamp).
	for f in $(find /var/log/ha-deploy/$ID -name '*.log' 2>/dev/null | sort | tail -n 2); do
		printf '\n---- %s\n' "$f"
		tail -n 80 "$f"
	done
	for f in $LOGS/web.log $LOGS/worker.log; do
		[ -f "$f" ] && { printf '\n---- %s\n' "$f"; tail -n 40 "$f"; }
	done
	[ -f "$STATE" ] && { printf '\n---- %s\n' "$STATE"; cat "$STATE"; echo; }
	return 0
}
fail() {
	printf '\nFAIL: %s\n' "$*" >&2
	echo "::error title=Release rehearsal failed::$*"
	dump
	exit 1
}
ok() { printf 'ok: %s\n' "$*"; }
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
as_service() { su -s /bin/sh $SVC_USER -c "$*"; }
uptime_s() { cut -d' ' -f1 /proc/uptime; }
since() { awk -v a="$1" -v b="$(uptime_s)" 'BEGIN { printf "%.1f", b - a }'; }
health_commit() {
	curl -s -m 5 "$HEALTH" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit"))' 2>/dev/null || true
}
# Wait up to 60 s for /healthz to report $1 ("None" for an install without a COMMIT file).
wait_commit() {
	for _ in $(seq 300); do [ "$(health_commit)" = "$1" ] && return 0; sleep 0.2; done
	return 1
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }

# One line per process of the app (gunicorn's master and workers, and the worker), from /proc
# (busybox ps cuts long command lines short): user, the real executable, the working directory,
# and argv[0], separated by "|". supervise-daemon carries the command line too, and is left out.
# The links are read as the service user: root in a container has no CAP_SYS_PTRACE, which reading
# another user's /proc/<pid>/exe needs.
app_procs() {
	for d in /proc/[0-9]*; do
		cmd=$(tr '\0' ' ' <"$d/cmdline" 2>/dev/null) || continue
		case $cmd in
			*supervise-daemon*) continue ;;
			*festival_planner.wsgi:app* | *"-m festival_planner.worker"*) ;;
			*) continue ;;
		esac
		uid=$(awk '/^Uid:/ { print $2 }' "$d/status" 2>/dev/null) || continue
		user=$(getent passwd "$uid" | cut -d: -f1)
		links=$(su -s /bin/sh "$user" -c "readlink $d/exe; readlink $d/cwd" 2>/dev/null | tr '\n' '|') || true
		printf '%s|%s%s|%s\n' "$user" "${links:-||}" "$(tr '\0' '\n' <"$d/cmdline" | sed -n 1p)" "$cmd"
	done
}
# Both services run, every process of the app as the service user, and each one matches the shell
# pattern $1 on "exe|cwd|argv0".
runs_as() {
	procs=$(app_procs)
	printf '%s\n' "$procs" | grep -q 'festival_planner\.wsgi:app' || fail "the web service is not running"
	printf '%s\n' "$procs" | grep -q -- '-m festival_planner\.worker' || fail "the worker is not running"
	old_ifs=$IFS
	IFS='
'
	for line in $procs; do
		user=${line%%|*}
		rest=${line#*|}
		where=${rest%|*}
		[ "$user" = $SVC_USER ] || fail "a process of the app runs as $user: $line"
		# shellcheck disable=SC2254 # $1 is a pattern on purpose
		case $where in $1) ;; *) fail "a process of the app runs from '$where', expected $1" ;; esac
	done
	IFS=$old_ifs
}
# Both services run from releases/$1, through /opt/festival-planner/current.
runs_release() {
	runs_as "$DEST/releases/$1/venv/bin/python*|$DEST/releases/$1|$DEST/current/venv/bin/python"
}
worker_starts() { grep -c 'worker started' $LOGS/worker.log 2>/dev/null || true; }
# Wait up to 20 s for the worker log to have more "worker started" lines than $1.
worker_restarted() {
	for _ in $(seq 100); do [ "$(worker_starts)" -gt "$1" ] && return 0; sleep 0.2; done
	return 1
}
markers_intact() {
	grep -q '^# rehearsal marker$' $CONF || fail "$1 lost the marker in $CONF"
	grep -q '^# rehearsal marker$' $SETTINGS || fail "$1 lost the marker in $SETTINGS"
	[ "$(cat $DATA/marker)" = marker ] || fail "$1 lost the marker in $DATA"
	[ -s $DATA/festival.db ] || fail "$1 lost the database in $DATA"
}

step "What the host already has: OpenRC, git, curl, python3"
apk add --no-cache openrc git curl python3 >/dev/null
# OpenRC in a container: it needs to believe it has booted, and that the network (which both
# services `need`) is provided by the host.
printf 'rc_sys="docker"\nrc_provide="loopback net"\n' >>/etc/rc.conf
mkdir -p /run/openrc /etc/logrotate.d && touch /run/openrc/softlevel

step "ha-deploy at ${HA_DEPLOY_SHA%"${HA_DEPLOY_SHA#???????}"}"
git clone -q "$HA_DEPLOY_REPO" /tmp/ha-deploy
git -C /tmp/ha-deploy -c advice.detachedHead=false checkout -q "$HA_DEPLOY_SHA"
sh /tmp/ha-deploy/install.sh >/tmp/ha-deploy-install.log 2>&1 || {
	cat /tmp/ha-deploy-install.log
	fail "ha-deploy's install.sh failed"
}

step "The repo: A is the commit under test, B is a good change, C cannot start"
A=$(git -c safe.directory='*' -C /src rev-parse HEAD)
install -d -o deploy -g deploy /srv/origin /srv/apps
git -c safe.directory='*' clone -q --bare file:///src "$ORIGIN"
chown -R deploy:deploy "$ORIGIN"
git_deploy "clone -q $ORIGIN $WORK"
git_deploy "-C $WORK checkout -q -B main $A"
as_deploy "echo '# rehearsal: release B' >>$WORK/festival_planner/__init__.py"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
# The web service imports wsgi.py with --preload: C's gunicorn exits at every start.
as_deploy "echo 'raise SystemExit(\"rehearsal: release C cannot start\")' >>$WORK/festival_planner/wsgi.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q -f $ORIGIN $A:refs/heads/main"
git_deploy "clone -q -b main $ORIGIN $CHECKOUT"
echo "A=$A B=$B C=$C"

step "0. the plain install (install.sh --with-cron) at A, running, with a marker in the secrets, the settings, and the data"
mkdir -p $DEST
git -c safe.directory='*' -C /src archive "$A" | tar -x -C $DEST
sh $DEST/deploy/alpine/install.sh --with-cron >/tmp/install.log 2>&1 || {
	cat /tmp/install.log
	fail "install.sh failed"
}
[ -x $DEST/.venv/bin/gunicorn ] || fail "install.sh built no $DEST/.venv"
# The example settings, with data_dir pointed at the service data directory, as the alpine job does.
sed "s|^data_dir = .*|data_dir = \"$DATA\"|" $DEST/config.example.toml >$SETTINGS
chown root:$SVC_USER $SETTINGS
chmod 640 $SETTINGS
echo '# rehearsal marker' >>$SETTINGS
# An adopted host may still name the old checkout in FP_ROOT: current must win over it.
printf "FP_ROOT='%s'\n# rehearsal marker\n" $DEST >>$CONF
as_service "echo marker >$DATA/marker"
start=$(uptime_s)
rc-service $WEB start >/dev/null
wait_commit None || fail "the plain install does not answer $HEALTH"
echo "cold start to /healthz (first start: migrations and seed): $(since "$start") s"
rc-service $WORKER start >/dev/null
worker_restarted 0 || fail "the worker did not log that it started"
runs_as "*|$DEST|$DEST/.venv/bin/python*"
markers_intact "the plain install"
ok "install.sh's services run from $DEST/.venv as $SVC_USER and answer /healthz (no commit)"

step "1. adopt at A, over the running plain install"
cat >/etc/ha-deploy/projects.conf <<REG
$ID name="Festival Planner" mode=release repo=SDNick484/festival-planner src=$CHECKOUT dest=$DEST service=$WEB,$WORKER user=$SVC_USER health=$HEALTH data=$DATA checks="$CHECKS"
REG
/opt/ha-deploy/bin/ha-deploy-root sync-doas
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml" || fail "deploy/app.toml is not a valid manifest"
as_deploy "ha-deploy manifest-check $CHECKOUT/deploy/app.toml --project $ID" ||
	fail "deploy/app.toml is outside the registry pins"
starts=$(worker_starts)
start=$(uptime_s)
as_deploy "ha-deploy adopt $ID --sha $A" >/tmp/adopt.log 2>&1 || {
	cat /tmp/adopt.log
	fail "adopt failed"
}
cat /tmp/adopt.log
echo "adopt took $(since "$start") s"
grep -q "as deploy-build: sh deploy/release/build.sh" /tmp/adopt.log || fail "the build did not run as deploy-build"
wait_commit "$A" || fail "health reports '$(health_commit)' after adopt, expected A"
[ "$(readlink -f $DEST/current)" = "$DEST/releases/$A" ] || fail "current points at $(readlink -f $DEST/current)"
runs_release "$A"
worker_restarted "$starts" || fail "the worker did not log that it started again after adopt"
[ "$(state 's["result"]')" = adopted ] || fail "state file result is $(state 's["result"]')"
[ "$(sed -n 1p $DEST/current/COMMIT)" = "$A" ] || fail "COMMIT in the release is not A"
for s in $WEB $WORKER; do
	cmp -s "/etc/init.d/$s" "$DEST/current/deploy/alpine/$s.initd" || fail "/etc/init.d/$s is not the release's init script"
done
[ -x "$CRON" ] || fail "apply-system wrote no $CRON"
for gone in tests docs .github pyproject.toml uv.lock .venv; do
	[ ! -e "$DEST/current/$gone" ] || fail "the release holds $gone"
done
markers_intact adopt
ok "adopted: both services run releases/A as $SVC_USER, health reports A, the worker started, and all three markers survive"

step "2. deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
starts=$(worker_starts)
as_deploy "ha-deploy run $ID deploy" >/dev/null || fail "deploy of B failed"
wait_commit "$B" || fail "health reports '$(health_commit)', expected B"
runs_release "$B"
worker_restarted "$starts" || fail "the worker did not log that it started after the deploy of B"
[ "$(state '(s["result"], s["running"], s["previous"])')" = "('deployed', '$B', '$A')" ] ||
	fail "state file after B: $(state 's')"
loose=$(find $DEST/releases $DEST/current ! -type l \( ! -user root -o -perm -0020 -o -perm -0002 \) | head -n 5)
[ -z "$loose" ] || fail "not root-owned, or writable by others, in a release: $loose"
markers_intact "the deploy of B"
ok "deployed B: health reports B, and both services run releases/B"

step "3. deploy C, which cannot start: the deployer must put B back"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
start=$(uptime_s)
if as_deploy "ha-deploy run $ID deploy" >/dev/null; then fail "deploy of C reported success"; fi
echo "the failed deploy and its rollback took $(since "$start") s"
wait_commit "$B" || fail "health reports '$(health_commit)' after the rollback, expected B"
runs_release "$B"
rc-service $WEB status >/dev/null || fail "$WEB is not running after the rollback"
rc-service $WORKER status >/dev/null || fail "$WORKER is not running after the rollback"
[ "$(state 's["result"]')" = rolled_back ] || fail "state file result is $(state 's["result"]')"
[ "$(state '"'"$C"'" in s["bad"]')" = True ] || fail "C is not on the state file's bad list"
grep -q 'rehearsal: release C cannot start' $LOGS/web.log || fail "web.log does not show why C failed"
markers_intact "the rollback"
ok "C was rolled back: health reports B, both services run releases/B, C is marked bad, and all three markers survive"

step "4. without what the plain install left in $DEST: a restart, check.sh, and the backup job"
find $DEST -mindepth 1 -maxdepth 1 ! -name releases ! -name current -exec rm -rf {} +
left=$(find $DEST -mindepth 1 -maxdepth 1 | sort | tr '\n' ' ')
[ "$left" = "$DEST/current $DEST/releases " ] || fail "$DEST still holds $left"
# Adoption step 6: the manifest's daily job replaces install.sh's crontab, which names the old copy.
grep -q "$DEST/scripts/backup.sh" /etc/crontabs/$SVC_USER || fail "install.sh's crontab is not what the adoption steps expect"
rm /etc/crontabs/$SVC_USER
starts=$(worker_starts)
start=$(uptime_s)
rc-service $WEB restart >/dev/null
wait_commit "$B" || fail "after a restart health reports '$(health_commit)', expected B"
echo "restart to /healthz (release, existing database): $(since "$start") s"
rc-service $WORKER restart >/dev/null
worker_restarted "$starts" || fail "the worker did not log that it started after the restart"
runs_release "$B"
out=$(sh $DEST/current/deploy/alpine/check.sh 2>&1) || {
	printf '%s\n' "$out"
	fail "check.sh fails on the release"
}
printf '%s\n' "$out"
printf '%s\n' "$out" | grep -q "^check.sh: ok ($DEST/current runs as $SVC_USER)$" || fail "check.sh did not check the release"
before=$(find $BACKUPS -name 'festival-*.db' | wc -l)
sh "$CRON" || fail "the backup job ($CRON) failed"
after=$(find $BACKUPS -name 'festival-*.db' | wc -l)
[ "$after" -gt "$before" ] || fail "the backup job wrote no backup in $BACKUPS"
owners=$(find $BACKUPS -name 'festival-*.db' ! -user $SVC_USER)
[ -z "$owners" ] || fail "backups not written as $SVC_USER: $owners"
mv $BACKUPS $BACKUPS.away
if sh "$CRON" 2>/tmp/backup.err; then fail "the backup job succeeded without $BACKUPS"; fi
mv $BACKUPS.away $BACKUPS
grep -q "$BACKUPS does not exist" /tmp/backup.err || fail "the backup job did not say why it failed: $(cat /tmp/backup.err)"
ok "both services, check.sh, and the backup job need only $DEST/current"

rc-service $WORKER stop >/dev/null
rc-service $WEB stop >/dev/null
printf '\nALL OK\n'
