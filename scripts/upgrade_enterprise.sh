#!/usr/bin/env bash
# Upgrade a self-hosted Dograh install to Dograh Enterprise with a licence key.
#
# Run it in the directory that holds docker-compose.yaml and .env:
#
#   ./upgrade_enterprise.sh --license-key <key>
#
# The licence key downloads the Enterprise release that matches the Dograh
# version you run, and the script checks it before anything changes. Your data
# and the rest of .env are untouched. Run it again to change the licence key or
# to move to another version; --community switches back.
#
#   --license-key <key>    licence key (or DOGRAH_LICENSE_KEY, or --license-file)
#   --license-file <path>  read the licence key from a file
#   --version <x.y.z>      Dograh version to install ("latest" for the newest
#                          release). Default: the version this install runs.
#   --bundle <dir>         take the release files from a directory instead of
#                          downloading them (servers without internet access)
#   --no-restart           prepare everything, but do not restart Dograh
#   --community            switch this install back to the Community edition
#   --status               show the edition and licence this install runs
#   --yes                  do not ask for confirmation
#
# Docs: https://docs.dograh.com/deployment/enterprise
set -euo pipefail

REPO="dograh-hq/dograh"
OVERLAY="docker-compose.enterprise.yaml"
# Where a licence key downloads Enterprise releases from.
RELEASES_URL="${DOGRAH_EE_RELEASES_URL:-https://api.keygen.sh/v1/accounts/dograh-com}"
RELEASES_URL="${RELEASES_URL%/}"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info() { echo -e "${BLUE}$*${NC}"; }
success() { echo -e "${GREEN}$*${NC}"; }
warn() { echo -e "${YELLOW}$*${NC}" >&2; }
fail() { echo -e "${RED}Error: $*${NC}" >&2; exit 1; }
usage() { sed -n '2,24p' "$0" | sed 's/^# \{0,1\}//'; }

LICENSE_KEY="${DOGRAH_LICENSE_KEY:-}"
LICENSE_FILE=""
VERSION=""
BUNDLE=""
MODE="upgrade"
RESTART=1
ASSUME_YES=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --license-key) LICENSE_KEY="${2:?--license-key needs a value}"; shift ;;
        --license-file) LICENSE_FILE="${2:?--license-file needs a path}"; shift ;;
        --version) VERSION="${2:?--version needs a value}"; shift ;;
        --bundle) BUNDLE="${2:?--bundle needs a directory}"; shift ;;
        --no-restart) RESTART=0 ;;
        --community) MODE="community" ;;
        --status) MODE="status" ;;
        --yes|-y) ASSUME_YES=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; fail "unknown option: $1" ;;
    esac
    shift
done

INSTALL_DIR="$(pwd)"
ENV_FILE="$INSTALL_DIR/.env"
WORK_DIR=""
# Working copies of .env, removed even when the script stops half-way.
ENV_TMP_FILES=()

cleanup() {
    [[ -z "$WORK_DIR" ]] || rm -rf "$WORK_DIR"
    (( ${#ENV_TMP_FILES[@]} == 0 )) || rm -f "${ENV_TMP_FILES[@]}"
    # Run through sudo, the files written here would be left root-owned. Hand
    # them back, as the other deployment scripts do.
    if [[ -n "${SUDO_UID:-}" && -n "${SUDO_GID:-}" ]]; then
        chown -R "$SUDO_UID:$SUDO_GID" "$ENV_FILE" "$INSTALL_DIR/enterprise" \
            "$INSTALL_DIR/$OVERLAY" 2>/dev/null || true
        chown "$SUDO_UID:$SUDO_GID" "$ENV_FILE".bak.* 2>/dev/null || true
    fi
}
trap cleanup EXIT

# ---------------------------------------------------------------------------
# .env helpers
# ---------------------------------------------------------------------------

env_value() {
    local key=$1 line
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            "$key"=*) printf '%s\n' "${line#*=}"; return 0 ;;
        esac
    done < "$ENV_FILE"
    return 1
}

set_env_value() {
    # set_env_value <file> <key> <value>
    # mktemp creates the copy readable by its owner only: it holds every secret
    # in .env.
    local file=$1 key=$2 value=$3 line updated=0 tmp
    tmp="$(mktemp "$1.tmp.XXXXXX")"
    ENV_TMP_FILES+=("$tmp")
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            "$key"=*) printf '%s=%s\n' "$key" "$value"; updated=1 ;;
            *) printf '%s\n' "$line" ;;
        esac
    done < "$file" > "$tmp"
    [[ "$updated" == 1 ]] || printf '%s=%s\n' "$key" "$value" >> "$tmp"
    # Written through, not moved over, so the file keeps its owner and mode.
    cat "$tmp" > "$file"
    rm -f "$tmp"
}

delete_env_value() {
    # delete_env_value <file> <key>
    local file=$1 key=$2 line tmp
    tmp="$(mktemp "$1.tmp.XXXXXX")"
    ENV_TMP_FILES+=("$tmp")
    while IFS= read -r line || [[ -n "$line" ]]; do
        case "$line" in
            "$key"=*) ;;
            *) printf '%s\n' "$line" ;;
        esac
    done < "$file" > "$tmp"
    cat "$tmp" > "$file"
    rm -f "$tmp"
}

backup_env() {
    local backup
    backup="$ENV_FILE.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$ENV_FILE" "$backup"
    chmod 600 "$backup"
    echo "  .env saved as $(basename "$backup")"
}

# ---------------------------------------------------------------------------
# Docker helpers
# ---------------------------------------------------------------------------

DOCKER=(docker)

require_docker() {
    command -v docker >/dev/null 2>&1 || fail "docker is not installed"
    if ! docker info >/dev/null 2>&1; then
        if command -v sudo >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1; then
            DOCKER=(sudo docker)
        else
            fail "cannot talk to Docker. Is it running, and may this user use it?"
        fi
    fi
    "${DOCKER[@]}" compose version >/dev/null 2>&1 || fail "docker compose (v2) is required"
}

compose() { "${DOCKER[@]}" compose "$@"; }

# Runs the licence check in an API container reached with the given Compose
# arguments. Its verdict is one line on stdout. Container start-up messages and
# library banners go to stderr, which is shown only when the check fails: there
# a traceback is the explanation.
licence_check() {
    local errors status=0
    errors="$(mktemp)"
    compose "$@" python -m api.ee.licensing 2>"$errors" || status=$?
    [[ "$status" == 0 ]] || cat "$errors" >&2
    rm -f "$errors"
    return "$status"
}

api_health() {
    # edition and version, as the running API reports them.
    compose exec -T api python -c '
import json, urllib.request
health = json.load(urllib.request.urlopen("http://localhost:8000/api/v1/health", timeout=5))
print(health.get("edition", "community"), health.get("version", ""))' 2>/dev/null
}

wait_for_api() {
    local wanted_edition=$1 wanted_version=$2 reported="" _
    info "Waiting for Dograh to come back up (this can take a few minutes)..."
    for _ in $(seq 1 90); do
        reported="$(api_health || true)"
        if [[ "$reported" == "$wanted_edition $wanted_version" ]] \
            || [[ -z "$wanted_version" && "$reported" == "$wanted_edition "* ]]; then
            return 0
        fi
        sleep 4
    done
    [[ -n "$reported" ]] || fail "the API did not become healthy. Check: docker compose logs api"
    fail "the API is up but reports '$reported' (expected '$wanted_edition $wanted_version'). Check: docker compose logs api"
}

dograh_is_running() {
    [[ -n "$(compose ps -q api 2>/dev/null || true)" ]]
}

restart_dograh() {
    info "Restarting the Dograh API and UI..."
    # Only these two change. --no-deps leaves the database, Redis and storage
    # containers exactly as they are.
    compose up -d --no-deps api ui
    # nginx (remote installs) holds on to the addresses of the old containers.
    if [[ -n "$(compose --profile remote ps -q nginx 2>/dev/null || true)" ]]; then
        compose --profile remote restart nginx >/dev/null
    fi
}

warn_about_old_start_script() {
    if [[ -f "$INSTALL_DIR/remote_up.sh" ]] \
        && grep -q -- 'up -d --pull always' "$INSTALL_DIR/remote_up.sh"; then
        warn "remote_up.sh in this directory predates Dograh Enterprise and cannot start it."
        warn "Run ./update_remote.sh once to refresh it before you use remote_up.sh again."
    fi
}

# ---------------------------------------------------------------------------
# Preconditions shared by every mode
# ---------------------------------------------------------------------------

[[ -f "$INSTALL_DIR/docker-compose.yaml" ]] \
    || fail "docker-compose.yaml not found in $INSTALL_DIR. Run this in your Dograh install directory."
[[ -f "$ENV_FILE" ]] || fail ".env not found in $INSTALL_DIR. Start Dograh once before upgrading it."
require_docker

CURRENT_EE_VERSION="$(env_value DOGRAH_EE_VERSION || true)"

if [[ "$MODE" == "status" ]]; then
    reported="$(api_health || true)"
    [[ -n "$reported" ]] || fail "the API is not running"
    echo "Edition: ${reported% *}"
    echo "Version: ${reported#* }"
    if [[ "${reported% *}" == "enterprise" ]]; then
        licence_check exec -T api || true
    elif [[ -n "$CURRENT_EE_VERSION" ]]; then
        warn "Dograh Enterprise $CURRENT_EE_VERSION is configured but not active. Check: docker compose logs api"
    fi
    exit 0
fi

if [[ "$MODE" == "community" ]]; then
    [[ -n "$CURRENT_EE_VERSION" ]] || fail "this install is not running Dograh Enterprise"
    # Enterprise pins the images to its own version. If docker-compose.yaml
    # still names an older one, dropping the overlay would start that older
    # Dograh against a database a newer one has migrated.
    base_tag="$(sed -n -E 's#^[[:space:]]*image:.*/dograh-api:([^[:space:]"]+).*#\1#p' \
        "$INSTALL_DIR/docker-compose.yaml" | head -1)"
    if [[ "$base_tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+ && "$base_tag" != "$CURRENT_EE_VERSION" ]]; then
        fail "docker-compose.yaml pins Dograh $base_tag, but this install runs $CURRENT_EE_VERSION.
Going back to Community would start the older version on a newer database.
Set the dograh-api and dograh-ui image tags in docker-compose.yaml to $CURRENT_EE_VERSION
(update_remote.sh does this on remote installs), then run this again."
    fi
    # An unpinned tag (:latest, what setup_remote.sh installs) names whatever
    # image this machine last pulled, which can be older than the Enterprise
    # version that migrated the database. Ask the image itself, and refuse when
    # it cannot answer.
    if [[ -n "$base_tag" && ! "$base_tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]]; then
        # Compose names the image exactly as `up` will after the switch: the
        # base file alone, with .env's REGISTRY unquoted and interpolated.
        base_images="$(compose -f docker-compose.yaml config --images)" \
            || fail "docker compose could not read docker-compose.yaml (its error is above). Fix that, then run this again."
        base_image="$(printf '%s\n' "$base_images" | grep -E '(^|/)dograh-api:' | head -1 || true)"
        base_version=""
        if [[ -n "$base_image" ]] && "${DOCKER[@]}" image inspect "$base_image" >/dev/null 2>&1; then
            base_version="$("${DOCKER[@]}" run --rm --entrypoint python "$base_image" -c '
import tomllib
print(tomllib.load(open("/app/api/pyproject.toml", "rb"))["project"]["version"])' 2>/dev/null || true)"
        fi
        # The overlay is still active, so a plain `docker compose pull` would
        # fetch the Enterprise images. Name the base file.
        pull_hint="Fetch the current Community images with
  docker compose -f docker-compose.yaml pull api ui
then run this again."
        if [[ -z "$base_version" ]]; then
            fail "Could not read the Dograh version of ${base_image:-the dograh-api image in docker-compose.yaml} on this machine.
Going back to Community without it could start an older version on a newer database.
$pull_hint"
        fi
        if [[ "$base_version" != "$CURRENT_EE_VERSION" \
            && "$(printf '%s\n%s\n' "$base_version" "$CURRENT_EE_VERSION" | sort -V | head -1)" == "$base_version" ]]; then
            fail "$base_image on this machine is Dograh $base_version, older than the $CURRENT_EE_VERSION this install runs.
Going back to Community would start the older version on a newer database.
$pull_hint"
        fi
    fi
    info "Switching back to the Community edition..."
    backup_env
    compose_file="$(env_value COMPOSE_FILE || true)"
    if [[ "$compose_file" == "docker-compose.yaml:$OVERLAY" ]]; then
        delete_env_value "$ENV_FILE" COMPOSE_FILE
        delete_env_value "$ENV_FILE" COMPOSE_PATH_SEPARATOR
    else
        set_env_value "$ENV_FILE" COMPOSE_FILE "${compose_file//:$OVERLAY/}"
    fi
    delete_env_value "$ENV_FILE" DOGRAH_EE_VERSION
    # Compose prefers the environment to .env; make sure they agree.
    unset COMPOSE_FILE COMPOSE_PATH_SEPARATOR DOGRAH_EE_VERSION
    if [[ "$RESTART" == 1 ]] && dograh_is_running; then
        restart_dograh
        wait_for_api community ""
    fi
    success "✓ This install runs the Community edition."
    echo "Enterprise features are off; data created with them is kept."
    echo "The licence key stays in .env, so you can upgrade again without it."
    exit 0
fi

# ---------------------------------------------------------------------------
# Upgrade
# ---------------------------------------------------------------------------

if [[ -f "$INSTALL_DIR/docker-compose.override.yaml" ]]; then
    fail "this install builds Dograh from source (docker-compose.override.yaml is present).
Enterprise releases pair with the published Dograh images. Switch to the prebuilt
images first: https://docs.dograh.com/deployment/docker"
fi
for tool in curl tar; do
    command -v "$tool" >/dev/null 2>&1 || fail "$tool is required"
done
if command -v sha256sum >/dev/null 2>&1; then
    sha256() { sha256sum "$@"; }
elif command -v shasum >/dev/null 2>&1; then
    sha256() { shasum -a 256 "$@"; }
else
    fail "sha256sum or shasum is required"
fi

# --- licence key -----------------------------------------------------------

if [[ -n "$LICENSE_FILE" ]]; then
    [[ -r "$LICENSE_FILE" ]] || fail "cannot read $LICENSE_FILE"
    LICENSE_KEY="$(cat "$LICENSE_FILE")"
fi
[[ -n "$LICENSE_KEY" ]] || LICENSE_KEY="$(env_value DOGRAH_LICENSE_KEY || true)"
if [[ -z "$LICENSE_KEY" && -t 0 ]]; then
    read -r -p "Dograh Enterprise licence key: " LICENSE_KEY
fi
# Keys get pasted from emails, which wrap long lines.
LICENSE_KEY="$(printf '%s' "$LICENSE_KEY" | tr -d '[:space:]')"
[[ -n "$LICENSE_KEY" ]] || fail "a licence key is required: --license-key <key>"
[[ "$LICENSE_KEY" =~ ^key/[A-Za-z0-9_=-]+\.[A-Za-z0-9_=-]+$ ]] \
    || fail "that does not look like a Dograh licence key. Copy it in full, starting with 'key/'."

# --- version ---------------------------------------------------------------

# The registry the Dograh images come from: wherever the running API came from,
# else what Compose would use.
REGISTRY_NAME=""
api_container="$(compose ps -q api 2>/dev/null | head -1 || true)"
if [[ -n "$api_container" ]]; then
    running_image="$("${DOCKER[@]}" inspect --format '{{.Config.Image}}' "$api_container" 2>/dev/null || true)"
    if [[ "$running_image" == */dograh-api* ]]; then
        REGISTRY_NAME="${running_image%/dograh-api*}"
    fi
fi
[[ -n "$REGISTRY_NAME" ]] || REGISTRY_NAME="${REGISTRY:-$(env_value REGISTRY || true)}"
REGISTRY_NAME="${REGISTRY_NAME:-dograhai}"
# start_docker.sh passes the registry in the shell only. Every Compose call
# below has to name the same one the running images came from.
export REGISTRY="$REGISTRY_NAME"

running_version() {
    # A pinned image tag names the version. An install on :latest has to be
    # asked, or its image inspected.
    local tag image reported
    tag="$(sed -n -E 's#^[[:space:]]*image:.*/dograh-api:([^[:space:]"]+).*#\1#p' \
        "$INSTALL_DIR/docker-compose.yaml" | head -1)"
    if [[ "$tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]]; then
        printf '%s\n' "$tag"
        return 0
    fi
    reported="$(api_health || true)"
    if [[ -n "${reported#* }" && "${reported#* }" != "dev" ]]; then
        printf '%s\n' "${reported#* }"
        return 0
    fi
    image="$REGISTRY_NAME/dograh-api:${tag:-latest}"
    "${DOCKER[@]}" image inspect "$image" >/dev/null 2>&1 || return 1
    "${DOCKER[@]}" run --rm --entrypoint python "$image" -c '
import tomllib
print(tomllib.load(open("/app/api/pyproject.toml", "rb"))["project"]["version"])' 2>/dev/null
}

if [[ "$VERSION" == "latest" ]]; then
    VERSION="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
        | grep -E '"tag_name":' | head -1 \
        | sed -E 's/.*"tag_name":[[:space:]]*"([^"]+)".*/\1/' || true)"
    [[ -n "$VERSION" ]] || fail "could not find the latest Dograh release. Pass --version <x.y.z>."
fi
VERSION="${VERSION#dograh-}"
VERSION="${VERSION#v}"
if [[ -z "$VERSION" ]]; then
    VERSION="$CURRENT_EE_VERSION"
fi
if [[ -z "$VERSION" ]]; then
    VERSION="$(running_version || true)"
    [[ -n "$VERSION" ]] \
        || fail "could not tell which Dograh version this install runs. Start it, or pass --version <x.y.z>."
fi
[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]] \
    || fail "'$VERSION' is not a Dograh version (expected something like 1.54.0)"

ARCH="$("${DOCKER[@]}" version --format '{{.Server.Arch}}')"
case "$ARCH" in
    amd64|x86_64) ARCH="amd64" ;;
    arm64|aarch64) ARCH="arm64" ;;
    *) fail "Dograh Enterprise is published for amd64 and arm64, not $ARCH" ;;
esac

UI_IMAGE="dograh-ui-ee:$VERSION"
MANIFEST="dograh-enterprise-$VERSION.sha256"
EE_ARCHIVE="dograh-ee-$VERSION.tar.gz"
UI_ARCHIVE="dograh-ui-ee-$VERSION-linux-$ARCH.tar.gz"
RELEASE_DIR="$INSTALL_DIR/enterprise/$VERSION"

echo ""
echo -e "${GREEN}Dograh Enterprise upgrade${NC}"
echo -e "  Install directory: ${BLUE}$INSTALL_DIR${NC}"
echo -e "  Dograh version:    ${BLUE}$VERSION${NC} ($ARCH)"
if [[ -n "$CURRENT_EE_VERSION" ]]; then
    echo -e "  Currently:         ${BLUE}Enterprise $CURRENT_EE_VERSION${NC}"
else
    echo -e "  Currently:         ${BLUE}Community${NC}"
fi
if [[ -n "$BUNDLE" ]]; then
    echo -e "  Release files:     ${BLUE}$BUNDLE${NC}"
fi
echo ""
if [[ "$RESTART" == 1 ]]; then
    echo "The API and UI restart at the end, which drops calls in progress."
fi
if [[ -t 0 && "$ASSUME_YES" != 1 ]]; then
    read -r -p "Proceed? [y/N]: " confirm
    [[ "$confirm" =~ ^[Yy] ]] || fail "aborted"
fi

# --- release files ---------------------------------------------------------

WORK_DIR="$(mktemp -d)"
chmod 700 "$WORK_DIR"
# The key goes to curl through a file, so it never shows in `ps`.
printf 'Authorization: License %s\n' "$LICENSE_KEY" > "$WORK_DIR/auth"

licence_code() {
    # What the release server says about the key itself: VALID, EXPIRED,
    # SUSPENDED... Prints nothing when it cannot be asked.
    printf '{"meta":{"key":"%s"}}' "$LICENSE_KEY" > "$WORK_DIR/validate"
    curl -sS --connect-timeout 20 -X POST \
        -H 'Content-Type: application/vnd.api+json' -H 'Accept: application/vnd.api+json' \
        --data-binary @"$WORK_DIR/validate" \
        "$RELEASES_URL/licenses/actions/validate-key" 2>/dev/null \
        | tr -d '\n' | sed -n 's/.*"code":[[:space:]]*"\([A-Z_]*\)".*/\1/p'
}

release_error() {
    # Explain a refused download. $1 = HTTP status, $2 = response body file.
    local status=$1 detail
    detail="$(tr -d '\n' < "$2" 2>/dev/null \
        | sed -n 's/.*"detail":[[:space:]]*"\([^"]*\)".*/\1/p' | head -c 300)"
    rm -f "$2"
    case "$status" in
        401) fail "the licence key was not accepted.
Check that it was copied in full. If it was replaced by a newer key, use that one." ;;
        403) fail "this licence cannot download Dograh Enterprise${detail:+: $detail}.
Contact Dograh." ;;
        404)
            # A release the licence may not have looks the same as one that
            # does not exist, so ask about the licence itself.
            if [[ "$(licence_code || true)" == "EXPIRED" ]]; then
                fail "this licence has expired. An expired licence downloads only the
Enterprise releases published before it expired, and Dograh Enterprise $VERSION
is not one of them. Contact Dograh to renew it."
            fi
            fail "there is no Dograh Enterprise release for Dograh $VERSION.
Update Dograh to a version that has one and run this again, or pass --version <x.y.z>." ;;
        *) fail "the download failed (HTTP $status)${detail:+: $detail}" ;;
    esac
}

fetch() {
    local name=$1 destination=$2 status progress=(-sS)
    if [[ -n "$BUNDLE" ]]; then
        [[ -f "$BUNDLE/$name" ]] || fail "$name is missing from $BUNDLE"
        cp "$BUNDLE/$name" "$destination"
        return 0
    fi
    [[ ! -t 2 ]] || progress=(--progress-bar)
    echo "  $name"
    status="$(curl "${progress[@]}" -L --retry 3 --connect-timeout 20 \
        -H @"$WORK_DIR/auth" -H 'Accept: application/vnd.api+json' \
        -o "$destination.part" -w '%{http_code}' \
        "$RELEASES_URL/artifacts/$name")" \
        || { rm -f "$destination.part"; fail "could not download $name from $RELEASES_URL. Check this server's internet access."; }
    if [[ "$status" != "200" ]]; then
        release_error "$status" "$destination.part"
    fi
    mv "$destination.part" "$destination"
}

checksum_ok() {
    # Whether $1 (a file in the release directory) matches the manifest.
    local name=$1 wanted actual
    wanted="$(awk -v name="$name" '{ file = $2; sub(/^\*/, "", file) } file == name { print $1 }' \
        "$RELEASE_DIR/$MANIFEST")"
    [[ -n "$wanted" && -f "$RELEASE_DIR/$name" ]] || return 1
    actual="$(sha256 "$RELEASE_DIR/$name" | awk '{ print $1 }')"
    [[ "$wanted" == "$actual" ]]
}

info "[1/4] Getting Dograh Enterprise $VERSION..."
# Nothing is written to the install until the licence has downloaded something.
fetch "$MANIFEST" "$WORK_DIR/$MANIFEST"
mkdir -p "$RELEASE_DIR"
mv "$WORK_DIR/$MANIFEST" "$RELEASE_DIR/$MANIFEST"
grep -q "$EE_ARCHIVE" "$RELEASE_DIR/$MANIFEST" \
    || fail "the release manifest does not list $EE_ARCHIVE"
grep -q "$UI_ARCHIVE" "$RELEASE_DIR/$MANIFEST" \
    || fail "Dograh Enterprise $VERSION has no UI image for $ARCH"

need_ui_image=1
if "${DOCKER[@]}" image inspect "$UI_IMAGE" >/dev/null 2>&1 \
    && [[ "$(cat "$RELEASE_DIR/.ui-image-loaded" 2>/dev/null)" == "$(grep "$UI_ARCHIVE" "$RELEASE_DIR/$MANIFEST")" ]]; then
    need_ui_image=0
fi
checksum_ok "$EE_ARCHIVE" || fetch "$EE_ARCHIVE" "$RELEASE_DIR/$EE_ARCHIVE"
checksum_ok "$EE_ARCHIVE" || fail "$EE_ARCHIVE does not match its checksum. Run this again."
if [[ "$need_ui_image" == 1 ]]; then
    checksum_ok "$UI_ARCHIVE" || fetch "$UI_ARCHIVE" "$RELEASE_DIR/$UI_ARCHIVE"
    checksum_ok "$UI_ARCHIVE" || fail "$UI_ARCHIVE does not match its checksum. Run this again."
fi
success "✓ Release files verified"

info "[2/4] Installing the Enterprise package and UI image..."
# Left alone when it is already this release: a running API may be using it.
if [[ ! -f "$RELEASE_DIR/ee/__init__.py" ]] \
    || [[ "$(cat "$RELEASE_DIR/.ee-installed" 2>/dev/null)" != "$(grep "$EE_ARCHIVE" "$RELEASE_DIR/$MANIFEST")" ]]; then
    rm -rf "$RELEASE_DIR/ee.new"
    mkdir -p "$RELEASE_DIR/ee.new"
    tar -xzf "$RELEASE_DIR/$EE_ARCHIVE" -C "$RELEASE_DIR/ee.new"
    [[ -f "$RELEASE_DIR/ee.new/ee/__init__.py" ]] || fail "$EE_ARCHIVE is not a Dograh Enterprise package"
    # The API container runs as its own unprivileged user.
    chmod -R a+rX "$RELEASE_DIR/ee.new"
    rm -rf "$RELEASE_DIR/ee"
    mv "$RELEASE_DIR/ee.new/ee" "$RELEASE_DIR/ee"
    # Anything else in the archive is not part of the package.
    rm -rf "$RELEASE_DIR/ee.new"
    grep "$EE_ARCHIVE" "$RELEASE_DIR/$MANIFEST" > "$RELEASE_DIR/.ee-installed"
fi

if [[ "$need_ui_image" == 1 ]]; then
    "${DOCKER[@]}" load -i "$RELEASE_DIR/$UI_ARCHIVE" >/dev/null
    "${DOCKER[@]}" image inspect "$UI_IMAGE" >/dev/null 2>&1 \
        || fail "$UI_ARCHIVE did not contain the image $UI_IMAGE"
    grep "$UI_ARCHIVE" "$RELEASE_DIR/$MANIFEST" > "$RELEASE_DIR/.ui-image-loaded"
    # The image lives in Docker now; the archive would only take up disk.
    rm -f "$RELEASE_DIR/$UI_ARCHIVE"
fi
success "✓ Installed in enterprise/$VERSION"

info "[3/4] Checking the licence against Dograh $VERSION..."
# The Compose overlay ships with Dograh, like docker-compose.yaml. A git
# checkout has it; update_remote.sh refreshes it; otherwise fetch it once.
if [[ -n "$BUNDLE" && -f "$BUNDLE/$OVERLAY" ]]; then
    cp "$BUNDLE/$OVERLAY" "$INSTALL_DIR/$OVERLAY"
elif curl -fsSL -o "$WORK_DIR/$OVERLAY" \
    "https://raw.githubusercontent.com/$REPO/dograh-v$VERSION/$OVERLAY" 2>/dev/null; then
    # Taken from this release on every run, so the overlay never lags the
    # package it is paired with.
    cp "$WORK_DIR/$OVERLAY" "$INSTALL_DIR/$OVERLAY"
elif [[ -f "$INSTALL_DIR/$OVERLAY" ]]; then
    warn "Could not fetch $OVERLAY for Dograh $VERSION; using the copy already in $INSTALL_DIR."
else
    fail "could not get $OVERLAY for Dograh $VERSION. Copy it from that release of the Dograh repository into $INSTALL_DIR and run this again."
fi

# The .env this install would run with. It replaces the real one only after
# the check below has passed with it.
CANDIDATE_ENV="$WORK_DIR/candidate.env"
cp "$ENV_FILE" "$CANDIDATE_ENV"
compose_file="$(env_value COMPOSE_FILE || true)"
if [[ -z "$compose_file" ]]; then
    compose_file="docker-compose.yaml:$OVERLAY"
elif [[ ":$compose_file:" != *":$OVERLAY:"* ]]; then
    compose_file="$compose_file:$OVERLAY"
fi
set_env_value "$CANDIDATE_ENV" COMPOSE_FILE "$compose_file"
set_env_value "$CANDIDATE_ENV" COMPOSE_PATH_SEPARATOR ":"
set_env_value "$CANDIDATE_ENV" DOGRAH_EE_VERSION "$VERSION"
set_env_value "$CANDIDATE_ENV" DOGRAH_LICENSE_KEY "$LICENSE_KEY"
# An install started with the registry only in the shell (start_docker.sh)
# would otherwise fall back to the default one on a plain `docker compose up`,
# and look for an image this machine never pulled.
if [[ "$REGISTRY_NAME" != "dograhai" ]] && ! env_value REGISTRY >/dev/null; then
    set_env_value "$CANDIDATE_ENV" REGISTRY "$REGISTRY_NAME"
fi
# Compose prefers the environment to an env file; make sure they agree.
export COMPOSE_FILE="$compose_file" COMPOSE_PATH_SEPARATOR=":"
export DOGRAH_EE_VERSION="$VERSION" DOGRAH_LICENSE_KEY="$LICENSE_KEY"

compose --env-file "$CANDIDATE_ENV" config -q \
    || fail "the Compose configuration would not be valid, so nothing was changed."
# One throwaway API container, exactly as Compose would start it, running only
# the licence check: the package has to load on this machine, match this
# Dograh version, and accept the key.
if ! licence_check --env-file "$CANDIDATE_ENV" run --rm --no-deps -T api; then
    fail "the check above failed, so nothing was changed. This install still runs as before."
fi
success "✓ Licence accepted"

info "[4/4] Switching this install to Dograh Enterprise..."
backup_env
cat "$CANDIDATE_ENV" > "$ENV_FILE"
success "✓ .env updated"

if [[ "$RESTART" != 1 ]] || ! dograh_is_running; then
    echo ""
    success "Dograh Enterprise $VERSION is installed. Start Dograh as you normally do to use it."
    warn_about_old_start_script
    exit 0
fi

restart_dograh
wait_for_api enterprise "$VERSION"
echo ""
success "✓ This install runs Dograh Enterprise $VERSION."
licence_check exec -T api || true
echo ""
echo "View the licence status under Platform Settings → Licence."
echo "To update Dograh later, run update_remote.sh (remote installs) or this script"
echo "with --version <x.y.z>: the Enterprise release moves with the Dograh version."
echo "To go back: $0 --community"
warn_about_old_start_script
