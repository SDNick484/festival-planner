#!/bin/sh
# Build one release for ha-deploy's release mode (deploy/app.toml names this as `build`).
#
# ha-deploy runs it as the unprivileged deploy-build user, in a read-only export of the commit (no
# .git), with only PATH, HOME, HADEPLOY_OUT, and HADEPLOY_SHA set. Everything the two services, their
# init scripts' start_pre, and the backup job read at run time goes into $HADEPLOY_OUT, which
# ha-deploy then installs as /opt/festival-planner/releases/<sha> and stamps with COMMIT (what
# /healthz reports). It writes no COMMIT or .ha-deploy (ha-deploy writes those) and no link that
# leaves the tree, and it starts nothing, so nothing outlives it.
#
# The app is not a package (pyproject.toml has `package = false`): the release is its source tree
# beside a venv that holds only the locked dependencies.
#   - The venv is `python3 -m venv --copies`: a default venv links bin/python3 to /usr/bin/python3,
#     a link that leaves the tree, which ha-deploy refuses. The system Python only: uv never
#     downloads one.
#   - The dependencies are exactly uv.lock's, without the dev group, with every hash checked:
#     `uv export --frozen` writes them (with hashes) from the lock without resolving anything, and
#     `uv pip sync --require-hashes` installs that list and nothing else into the venv. A lock that
#     is missing, or a package whose hash does not match, fails the build.
#   - The init scripts start gunicorn as `venv/bin/python -m gunicorn`, never through
#     venv/bin/gunicorn, whose first line names the interpreter's build-time path.
# Needs python3 and uv on the host before the first build (the plain install.sh installs both; they
# are also in the manifest's apk_packages).
set -eu
: "${HADEPLOY_OUT:?run by ha-deploy, or set HADEPLOY_OUT to an empty directory}"
out=$HADEPLOY_OUT
umask 022

# The export is read-only: the requirements list and uv's cache go to a scratch directory, never
# beside the sources. Not $HOME either: ha-deploy starts the build through su-exec, which sets HOME
# to deploy-build's home in /etc/passwd (/var/empty on Alpine), where nothing can be written.
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_NO_PROGRESS=1 UV_CACHE_DIR="$work/cache"

uv export --frozen --no-dev --no-emit-project --format requirements.txt --no-header \
    --output-file "$work/requirements.txt" >/dev/null
grep -q -- '--hash=sha256:' "$work/requirements.txt" || {
    echo "build.sh: uv export wrote no hashes" >&2
    exit 1
}

python3 -m venv --copies --without-pip "$out/venv"
uv pip sync --require-hashes --python "$out/venv/bin/python" "$work/requirements.txt"

# The source tree the services and the backup job run from. Not tests, docs, or CI files.
cp -R festival_planner "$out/festival_planner"
find "$out/festival_planner" -name __pycache__ -type d -prune -exec rm -rf {} +
mkdir -p "$out/scripts" "$out/deploy/alpine"
cp scripts/backup.sh "$out/scripts/backup.sh"
cp deploy/alpine/check.sh "$out/deploy/alpine/check.sh"
cp config.example.toml "$out/config.example.toml"

# Bytecode, checked against each source's hash rather than its mtime: ha-deploy copies the output
# into the release, which gives every file a new mtime, and the service user cannot write a fresh
# .pyc into the root-owned release.
"$out/venv/bin/python" -m compileall -q -j 0 --invalidation-mode checked-hash \
    "$out/venv/lib" "$out/festival_planner" >/dev/null

# The release must start: import the app's entry points with the venv's interpreter (without
# loading a config, which the build has none of).
(cd "$out" && ./venv/bin/python -B -c 'import festival_planner.web, festival_planner.worker, gunicorn')
echo "build.sh: release for ${HADEPLOY_SHA:-unknown commit} in $out"
