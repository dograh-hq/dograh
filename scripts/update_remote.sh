#!/bin/bash
set -euo pipefail

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB_PATH="$SCRIPT_DIR/lib/setup_common.sh"
BOOTSTRAP_LIB=""

if [[ ! -f "$LIB_PATH" ]]; then
    BOOTSTRAP_LIB="$(mktemp)"
    curl -fsSL -o "$BOOTSTRAP_LIB" "https://raw.githubusercontent.com/dograh-hq/dograh/main/scripts/lib/setup_common.sh"
    LIB_PATH="$BOOTSTRAP_LIB"
fi

cleanup() {
    if [[ -n "$BOOTSTRAP_LIB" ]]; then
        rm -f "$BOOTSTRAP_LIB"
    fi
    # When run via sudo (the common case: docker access, root-owned installs),
    # the refreshed deployment files and the rewritten .env become root-owned,
    # breaking later sudo-less edits. Hand the install back to the user who
    # invoked sudo; a no-op for unprivileged runs and real root, where SUDO_UID
    # is unset. Runs from the EXIT trap so a mid-update failure also leaves
    # ownership fixed.
    if [[ -n "${SUDO_UID:-}" && -n "${SUDO_GID:-}" && -n "${DOGRAH_DEPLOY_PROJECT_DIR:-}" && -d "$DOGRAH_DEPLOY_PROJECT_DIR" ]]; then
        echo -e "${BLUE}Restoring ownership of $DOGRAH_DEPLOY_PROJECT_DIR to ${SUDO_USER:-uid $SUDO_UID}...${NC}"
        chown -R "$SUDO_UID:$SUDO_GID" "$DOGRAH_DEPLOY_PROJECT_DIR" || true
    fi
}
trap cleanup EXIT

# shellcheck disable=SC1090
. "$LIB_PATH"

REPO="dograh-hq/dograh"
TIMESTAMP=$(date +%Y%m%d-%H%M%S)

generate_secret() {
    if command -v python3 >/dev/null 2>&1 && python3 -c 'import secrets; print(secrets.token_hex(32))'; then
        return
    fi

    if command -v openssl >/dev/null 2>&1 && openssl rand -hex 32; then
        return
    fi

    if [[ -r /dev/urandom ]] && command -v od >/dev/null 2>&1 && command -v tr >/dev/null 2>&1 && od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; then
        return
    fi

    dograh_fail "Could not generate a secret. Install python3 or openssl, or set missing secrets manually in .env."
}

generate_minio_root_user() {
    printf 'dograh%s\n' "$(generate_secret | cut -c1-12)"
}

echo -e "${BLUE}"
echo "╔══════════════════════════════════════════════════════════════╗"
echo "║                  Dograh Remote Update                        ║"
echo "║  Refresh deployment files and validate runtime config        ║"
echo "╚══════════════════════════════════════════════════════════════╝"
echo -e "${NC}"

[[ -f docker-compose.yaml ]] || dograh_fail "docker-compose.yaml not found in $(pwd)"
[[ -f .env ]] || dograh_fail ".env not found in $(pwd)"

if [[ -f docker-compose.override.yaml ]]; then
    echo -e "${YELLOW}Build-mode install detected (docker-compose.override.yaml present).${NC}"
    echo ""
    echo -e "${YELLOW}This script is for prebuilt installs only. For build mode, update via git:${NC}"
    echo ""
    echo -e "  ${BLUE}git fetch${NC}"
    echo -e "  ${BLUE}git checkout <tag>      # or: git pull${NC}"
    echo -e "  ${BLUE}git submodule update --init --recursive -- pipecat${NC}"
    echo -e "  ${BLUE}./remote_up.sh --build${NC}"
    echo ""
    echo -e "${YELLOW}See https://docs.dograh.com/deployment/update#updating-a-source-build${NC}"
    exit 1
fi

_caller_FASTAPI_WORKERS="${FASTAPI_WORKERS:-}"
_caller_TARGET_VERSION="${TARGET_VERSION:-}"

DOGRAH_DEPLOY_PROJECT_DIR="$(pwd)"
dograh_load_env_file .env

[[ -n "${TURN_SECRET:-}" ]] || dograh_fail "TURN_SECRET not found in .env"

if [[ -n "$_caller_FASTAPI_WORKERS" ]]; then
    FASTAPI_WORKERS="$_caller_FASTAPI_WORKERS"
fi

if [[ -z "${FASTAPI_WORKERS:-}" ]]; then
    if [[ -t 0 ]]; then
        echo ""
        echo -e "${YELLOW}FASTAPI_WORKERS not set in .env. Number of uvicorn workers nginx will load-balance:${NC}"
        read -p "[2]: " FASTAPI_WORKERS
        FASTAPI_WORKERS="${FASTAPI_WORKERS:-2}"
    else
        FASTAPI_WORKERS="2"
    fi
fi

[[ "$FASTAPI_WORKERS" =~ ^[1-9][0-9]*$ ]] || dograh_fail "FASTAPI_WORKERS must be a positive integer (got: $FASTAPI_WORKERS)"

TARGET_VERSION="${_caller_TARGET_VERSION:-${TARGET_VERSION:-}}"

if [[ -z "$TARGET_VERSION" ]]; then
    dograh_info "Fetching latest release tag from GitHub..."
    LATEST_TAG=$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
        | grep -E '"tag_name":' | head -1 \
        | sed -E 's/.*"tag_name":[[:space:]]*"([^"]+)".*/\1/' || true)

    if [[ -z "$LATEST_TAG" ]]; then
        dograh_warn "Could not auto-discover latest tag - defaulting to 'main'."
        LATEST_TAG="main"
    fi

    if [[ -t 0 ]]; then
        echo ""
        echo -e "${YELLOW}Target version. Accepted forms: bare semver (1.28.0), v-prefixed (v1.28.0),${NC}"
        echo -e "${YELLOW}full git tag (dograh-v1.28.0), or 'main' for the latest deployment files.${NC}"
        read -p "[$LATEST_TAG]: " TARGET_VERSION
        TARGET_VERSION="${TARGET_VERSION:-$LATEST_TAG}"
    else
        TARGET_VERSION="$LATEST_TAG"
    fi
fi

if [[ "$TARGET_VERSION" == "latest" ]]; then
    TARGET_VERSION=$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
        | grep -E '"tag_name":' | head -1 \
        | sed -E 's/.*"tag_name":[[:space:]]*"([^"]+)".*/\1/' || true)
    [[ -n "$TARGET_VERSION" ]] || dograh_fail "could not resolve 'latest' to a release tag"
fi

TRY_TAGS=("$TARGET_VERSION")
case "$TARGET_VERSION" in
    main|HEAD)
        ;;
    dograh-*)
        ;;
    v*)
        TRY_TAGS+=("dograh-$TARGET_VERSION")
        ;;
    *)
        TRY_TAGS+=("dograh-v$TARGET_VERSION" "v$TARGET_VERSION" "dograh-$TARGET_VERSION")
        ;;
esac

dograh_info "Validating target version: $TARGET_VERSION..."
RESOLVED_TAG=""
for tag in "${TRY_TAGS[@]}"; do
    if curl -fsI "https://raw.githubusercontent.com/$REPO/$tag/docker-compose.yaml" >/dev/null 2>&1; then
        RESOLVED_TAG="$tag"
        break
    fi
done

[[ -n "$RESOLVED_TAG" ]] || dograh_fail "could not find a git tag matching '$TARGET_VERSION'"

if [[ "$RESOLVED_TAG" != "$TARGET_VERSION" ]]; then
    dograh_success "✓ Resolved '$TARGET_VERSION' to git tag '$RESOLVED_TAG'"
fi

TARGET_VERSION="$RESOLVED_TAG"
RAW_BASE="https://raw.githubusercontent.com/$REPO/$TARGET_VERSION"
IMAGE_TAG=""

case "$TARGET_VERSION" in
    dograh-v*) IMAGE_TAG="${TARGET_VERSION#dograh-v}" ;;
    v*) IMAGE_TAG="${TARGET_VERSION#v}" ;;
    main|HEAD) IMAGE_TAG="" ;;
    *) [[ "$TARGET_VERSION" =~ ^[0-9] ]] && IMAGE_TAG="$TARGET_VERSION" ;;
esac

if [[ -n "$IMAGE_TAG" ]]; then
    if curl -fsI "https://hub.docker.com/v2/repositories/dograhai/dograh-api/tags/$IMAGE_TAG/" >/dev/null 2>&1; then
        dograh_success "✓ Image tag :$IMAGE_TAG found on Docker Hub"
    else
        dograh_warn "Warning: image tag :$IMAGE_TAG not found on Docker Hub - leaving images at :latest"
        IMAGE_TAG=""
    fi
fi

# A Dograh Enterprise release is built for exactly one Dograh version, so an
# Enterprise install has to move both together.
ENTERPRISE_VERSION="${DOGRAH_EE_VERSION:-}"
if [[ -n "$ENTERPRISE_VERSION" && -z "$IMAGE_TAG" ]]; then
    dograh_fail "This install runs Dograh Enterprise, which is published per Dograh release. Choose a release version (TARGET_VERSION=x.y.z, one with a Dograh Enterprise release) instead of '$TARGET_VERSION'."
fi

echo ""
echo -e "${GREEN}Update plan:${NC}"
echo -e "  Server IP:        ${BLUE}$(dograh_infer_server_ip "$(pwd)" || echo "unknown")${NC}"
echo -e "  Target version:   ${BLUE}$TARGET_VERSION${NC}"
echo -e "  FastAPI workers:  ${BLUE}$FASTAPI_WORKERS${NC}  (ports 8000..$((8000 + FASTAPI_WORKERS - 1)))"
if [[ -n "$ENTERPRISE_VERSION" ]]; then
    echo -e "  Edition:          ${BLUE}Enterprise $ENTERPRISE_VERSION → $IMAGE_TAG${NC}"
fi
echo ""
echo -e "${YELLOW}Files that will be replaced (backups saved with suffix .bak.$TIMESTAMP):${NC}"
echo "  - docker-compose.yaml   (pulled from GitHub at $TARGET_VERSION)"
echo "  - remote_up.sh          (startup wrapper / preflight)"
echo "  - scripts/run_dograh_init.sh"
echo "  - scripts/lib/setup_common.sh"
echo "  - deploy/templates/*.template"
echo "  - .env                  (canonical remote keys synchronized)"
if [[ -n "$ENTERPRISE_VERSION" ]]; then
    echo "  - upgrade_enterprise.sh, docker-compose.enterprise.yaml"
    echo "  - enterprise/$IMAGE_TAG   (downloaded with your licence key)"
fi
echo "  - legacy nginx.conf / turnserver.conf backups will be kept if those files still exist"
echo ""

if [[ -t 0 && "${DOGRAH_UPDATE_YES:-}" != "1" ]]; then
    read -p "Proceed? [y/N]: " confirm
    if ! [[ "$confirm" =~ ^[Yy] ]]; then
        echo -e "${RED}Aborted.${NC}"
        exit 1
    fi
fi

echo ""
echo -e "${BLUE}[1/3] Backing up existing files...${NC}"
for f in \
    docker-compose.yaml \
    nginx.conf \
    turnserver.conf \
    .env \
    remote_up.sh \
    upgrade_enterprise.sh \
    docker-compose.enterprise.yaml \
    scripts/run_dograh_init.sh \
    scripts/lib/setup_common.sh \
    deploy/templates/nginx.remote.conf.template \
    deploy/templates/turnserver.remote.conf.template
do
    if [[ -f "$f" ]]; then
        mkdir -p "$(dirname "$f")"
        cp -p "$f" "$f.bak.$TIMESTAMP"
        echo -e "  ${GREEN}✓ $f → $f.bak.$TIMESTAMP${NC}"
    fi
done

if [[ -n "$ENTERPRISE_VERSION" ]]; then
    # Before anything else changes: if the licence cannot download this release
    # (not published yet, or the licence lapsed before it was), stop here with
    # the install exactly as it was. .env moves to the new release only once
    # the download has been verified.
    echo -e "${BLUE}Enterprise: fetching Dograh Enterprise $IMAGE_TAG...${NC}"
    dograh_download_bundle_file_for_ref upgrade_enterprise.sh "scripts/upgrade_enterprise.sh" "$TARGET_VERSION"
    chmod +x upgrade_enterprise.sh
    ./upgrade_enterprise.sh --version "$IMAGE_TAG" --no-restart --yes
fi

echo -e "${BLUE}[2/3] Downloading deployment bundle at $TARGET_VERSION...${NC}"
curl -fsSL -o docker-compose.yaml "$RAW_BASE/docker-compose.yaml"
dograh_download_remote_support_bundle "$(pwd)" "$TARGET_VERSION"
if [[ -n "$ENTERPRISE_VERSION" ]]; then
    dograh_download_bundle_file_for_ref docker-compose.enterprise.yaml "docker-compose.enterprise.yaml" "$TARGET_VERSION"
fi
rm -f nginx.conf turnserver.conf

if [[ -n "$IMAGE_TAG" ]]; then
    sed -i.tmp -E "s#(dograh-(api|ui)):latest#\1:$IMAGE_TAG#g" docker-compose.yaml
    rm -f docker-compose.yaml.tmp
    dograh_success "✓ docker-compose.yaml updated; images pinned to :$IMAGE_TAG"
else
    dograh_success "✓ docker-compose.yaml updated (image tags left at :latest)"
fi

echo -e "${BLUE}[3/3] Synchronizing environment and validating init-based remote config...${NC}"
dograh_set_env_key .env FASTAPI_WORKERS "$FASTAPI_WORKERS"
if [[ -z "${REDIS_PASSWORD:-}" ]]; then
    dograh_set_env_key .env REDIS_PASSWORD "$(generate_secret)"
    dograh_success "✓ REDIS_PASSWORD created in .env"
fi
if [[ -z "${MINIO_ROOT_USER:-}" ]]; then
    if [[ -n "${MINIO_ACCESS_KEY:-}" ]]; then
        dograh_set_env_key .env MINIO_ROOT_USER "$MINIO_ACCESS_KEY"
        dograh_success "✓ MINIO_ROOT_USER created in .env from existing MINIO_ACCESS_KEY"
    else
        dograh_set_env_key .env MINIO_ROOT_USER "$(generate_minio_root_user)"
        dograh_success "✓ MINIO_ROOT_USER created in .env"
    fi
fi
if [[ -z "${MINIO_ROOT_PASSWORD:-}" ]]; then
    if [[ -n "${MINIO_SECRET_KEY:-}" ]]; then
        dograh_set_env_key .env MINIO_ROOT_PASSWORD "$MINIO_SECRET_KEY"
        dograh_success "✓ MINIO_ROOT_PASSWORD created in .env from existing MINIO_SECRET_KEY"
    else
        dograh_set_env_key .env MINIO_ROOT_PASSWORD "$(generate_secret)"
        dograh_success "✓ MINIO_ROOT_PASSWORD created in .env"
    fi
fi
dograh_prepare_remote_install "$(pwd)"
docker compose config -q
dograh_success "✓ Remote init configuration validated"

echo ""
echo -e "${GREEN}╔══════════════════════════════════════════════════════════════╗${NC}"
echo -e "${GREEN}║                   Update Prepared!                           ║${NC}"
echo -e "${GREEN}╚══════════════════════════════════════════════════════════════╝${NC}"
echo ""
echo -e "Backups: ${BLUE}*.bak.$TIMESTAMP${NC}"
echo ""
echo -e "${YELLOW}To apply, restart through the validated wrapper:${NC}"
echo ""
echo -e "  ${BLUE}./remote_up.sh${NC}"
echo ""
echo -e "${YELLOW}To roll back, restore the backups and re-run the wrapper:${NC}"
echo ""
echo -e "  ${BLUE}for f in docker-compose.yaml docker-compose.enterprise.yaml upgrade_enterprise.sh nginx.conf turnserver.conf .env remote_up.sh scripts/run_dograh_init.sh scripts/lib/setup_common.sh deploy/templates/nginx.remote.conf.template deploy/templates/turnserver.remote.conf.template; do${NC}"
echo -e "  ${BLUE}  [[ -f \"\$f.bak.$TIMESTAMP\" ]] && cp \"\$f.bak.$TIMESTAMP\" \"\$f\"${NC}"
echo -e "  ${BLUE}done${NC}"
echo -e "  ${BLUE}./remote_up.sh${NC}"
echo ""
