#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# mcx-cli WSL2 / Linux Environment Setup Script
#
# Installs and configures:
#   1. System build dependencies (apt)
#   2. Python >= 3.10 (prefers pyenv global) + west + PyYAML + SDK reqs
#   3. CMake 3.31.12 -> <prefix> (prebuilt GitHub release or source build)
#   4. Ninja 1.12.1 -> <prefix>/bin (default: /usr/local/bin)
#   5. Arm GNU Toolchain 14.2.Rel1 -> <toolchain-dir> (default: ~/opt)
#   6. libyaml 0.2.5 + Ruby 3.2.6 + required gems -> <prefix> (built in /tmp)
#   7. ~/.bashrc environment exports & mcx-cli symlink in <prefix>/bin
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Versions
ARMGCC_VERSION="14.2.rel1"
CMAKE_VERSION="3.31.12"
NINJA_VERSION="1.12.1"
LIBYAML_VERSION="0.2.5"
RUBY_VERSION="3.2.6"
DEFAULT_PYTHON_VERSION="3.11.4"
MIN_PYTHON_VERSION="3.10.0"
MIN_CMAKE_VERSION="3.27.0"
MAX_CMAKE_VERSION="4.0.0"
MIN_NINJA_VERSION="1.12.0"
MIN_RUBY_VERSION="3.1.2"

# Defaults
INSTALL_PREFIX="/usr/local"
TOOLCHAIN_DIR="$HOME/opt"
BUILD_TMP_DIR="/tmp/mcx_cli_setup_build"
TARGET_PY_VER=""
SDK_DIR=""
INSTALL_SDK_REQS=0
CMAKE_FROM_SOURCE=0
SKIP_APT=0
KEEP_TMP=0
DRY_RUN=0

# Runtime state
HOST_ARCH=""
NINJA_ASSET=""
PYENV_BIN=""
PYTHON_BIN=""
USE_PYENV=0

log_info()  { printf '[INFO]  %s\n' "$*"; }
log_ok()    { printf '[OK]    %s\n' "$*"; }
log_warn()  { printf '[WARN]  %s\n' "$*" >&2; }
log_error() { printf '[ERROR] %s\n' "$*" >&2; }

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Idempotent setup script for mcx-cli development environment on Ubuntu/WSL2.

Options:
  -h, --help                  Show this help message and exit
  --python-version <ver>      Specify Python version for pyenv (default: reuse >=3.10 or install ${DEFAULT_PYTHON_VERSION})
  --install-sdk-reqs          Also install Python packages from SDK requirements.txt (off by default)
  --sdk-dir <path>            Path to MCUXpresso SDK (used with --install-sdk-reqs; auto-detected from ~/.mcx-cli/config.json if omitted)
  --prefix <dir>              Install prefix for built binaries/libs (default: ${INSTALL_PREFIX})
  --toolchain-dir <dir>       Install directory for Arm GNU Toolchain (default: ${TOOLCHAIN_DIR})
  --cmake-from-source         Build CMake from GitHub source tarball instead of prebuilt binary
  --skip-apt                  Skip apt package checks and installation
  --keep-tmp                  Keep temporary build directory (${BUILD_TMP_DIR}) after completion
  --dry-run                   Print planned actions without modifying the system
EOF
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            -h|--help)
                usage
                exit 0
                ;;
            --python-version)
                [[ $# -ge 2 ]] || { log_error "--python-version requires a value"; exit 1; }
                TARGET_PY_VER="$2"
                shift 2
                ;;
            --sdk-dir)
                [[ $# -ge 2 ]] || { log_error "--sdk-dir requires a value"; exit 1; }
                SDK_DIR="$2"
                shift 2
                ;;
            --install-sdk-reqs)
                INSTALL_SDK_REQS=1
                shift
                ;;
            --prefix)
                [[ $# -ge 2 ]] || { log_error "--prefix requires a value"; exit 1; }
                INSTALL_PREFIX="$2"
                shift 2
                ;;
            --toolchain-dir)
                [[ $# -ge 2 ]] || { log_error "--toolchain-dir requires a value"; exit 1; }
                TOOLCHAIN_DIR="$2"
                shift 2
                ;;
            --cmake-from-source)
                CMAKE_FROM_SOURCE=1
                shift
                ;;
            --skip-apt)
                SKIP_APT=1
                shift
                ;;
            --keep-tmp)
                KEEP_TMP=1
                shift
                ;;
            --dry-run)
                DRY_RUN=1
                shift
                ;;
            *)
                log_error "Unknown option: $1"
                usage
                exit 1
                ;;
        esac
    done

    case "$(uname -m)" in
        x86_64|amd64)
            HOST_ARCH="x86_64"
            NINJA_ASSET="ninja-linux.zip"
            ;;
        aarch64|arm64)
            HOST_ARCH="aarch64"
            NINJA_ASSET="ninja-linux-aarch64.zip"
            ;;
        *)
            log_error "Unsupported Linux host architecture: $(uname -m) (supported: x86_64, aarch64)"
            exit 1
            ;;
    esac

    PREFIX_BIN="${INSTALL_PREFIX%/}/bin"
    ARMGCC_DIR="${TOOLCHAIN_DIR%/}/arm-gnu-toolchain-${ARMGCC_VERSION}-${HOST_ARCH}-arm-none-eabi"
}

cleanup() {
    if [[ "$KEEP_TMP" -eq 0 && -d "$BUILD_TMP_DIR" ]]; then
        # Leave BUILD_TMP_DIR before deleting it so subsequent commands don't hit getcwd ENOENT
        cd / || true
        rm -rf "$BUILD_TMP_DIR"
    fi
}
trap cleanup EXIT

# Compare versions: returns 0 if $1 >= $2
version_ge() {
    printf '%s\n%s\n' "$2" "$1" | sort -V -C
}

# Run command directly if target path is writable (or root), else elevate via sudo
run_privileged() {
    local target_path="$1"
    shift
    local check_path="$target_path"
    while [[ ! -e "$check_path" && "$check_path" != "/" ]]; do
        check_path="$(dirname "$check_path")"
    done

    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] $*"
        return 0
    fi

    if [[ $EUID -eq 0 || -w "$check_path" ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

run_cmd() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] $*"
        return 0
    fi
    "$@"
}

ensure_build_tmp() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] mkdir -p $BUILD_TMP_DIR"
        return 0
    fi
    mkdir -p "$BUILD_TMP_DIR"
}

step_1_system_deps() {
    log_info "Step 1/10: Checking system base packages and build dependencies..."
    if [[ "$SKIP_APT" -eq 1 ]]; then
        log_info "Skipping apt checks (--skip-apt)."
        return 0
    fi

    local required_pkgs=(
        git curl wget unzip xz-utils
        build-essential pkg-config autoconf bison flex
        libssl-dev zlib1g-dev libreadline-dev libffi-dev
        libncurses5-dev libncursesw5-dev libxml2-dev libxslt1-dev
    )
    local missing_pkgs=()
    local pkg

    if ! command -v dpkg-query >/dev/null 2>&1; then
        log_warn "dpkg-query not found; skipping apt package verification."
        return 0
    fi

    for pkg in "${required_pkgs[@]}"; do
        if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q "install ok installed"; then
            missing_pkgs+=("$pkg")
        fi
    done

    if [[ ${#missing_pkgs[@]} -eq 0 ]]; then
        log_ok "All system build dependencies are already installed."
        return 0
    fi

    log_info "Missing apt packages: ${missing_pkgs[*]}"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] sudo apt update && sudo apt install -y ${missing_pkgs[*]}"
        return 0
    fi

    if [[ $EUID -eq 0 ]]; then
        apt-get update
        apt-get install -y "${missing_pkgs[@]}"
    else
        sudo apt-get update
        sudo apt-get install -y "${missing_pkgs[@]}"
    fi
    log_ok "System dependencies installed."
}

step_2_python_pyenv() {
    log_info "Step 2/10: Configuring Python >= ${MIN_PYTHON_VERSION} (pyenv preferred)..."

    if command -v pyenv >/dev/null 2>&1; then
        PYENV_BIN="$(command -v pyenv)"
    elif [[ -x "${PYENV_ROOT:-$HOME/.pyenv}/bin/pyenv" ]]; then
        PYENV_BIN="${PYENV_ROOT:-$HOME/.pyenv}/bin/pyenv"
    fi

    if [[ -n "$PYENV_BIN" ]]; then
        USE_PYENV=1
        export PYENV_ROOT="${PYENV_ROOT:-$HOME/.pyenv}"
        export PATH="$PYENV_ROOT/shims:$PYENV_ROOT/bin:$PATH"
        log_info "Detected pyenv: $PYENV_BIN"

        local chosen_ver=""
        if [[ -n "$TARGET_PY_VER" ]]; then
            chosen_ver="$TARGET_PY_VER"
            if ! "$PYENV_BIN" versions --bare | grep -qx "$chosen_ver"; then
                log_info "Installing Python ${chosen_ver} via pyenv..."
                run_cmd "$PYENV_BIN" install -s "$chosen_ver"
            fi
        else
            # Pick highest already-installed bare Python version >= MIN_PYTHON_VERSION (ignore virtualenvs with '/')
            local candidate
            candidate="$("$PYENV_BIN" versions --bare | grep -E '^[0-9]+\.[0-9]+(\.[0-9]+)?$' | sort -V | while IFS= read -r ver; do
                if version_ge "$ver" "$MIN_PYTHON_VERSION"; then
                    printf '%s\n' "$ver"
                fi
            done | tail -n 1 || true)"

            if [[ -n "$candidate" ]]; then
                chosen_ver="$candidate"
                log_info "Found existing pyenv Python >= ${MIN_PYTHON_VERSION}: ${chosen_ver}"
            else
                chosen_ver="$DEFAULT_PYTHON_VERSION"
                log_info "No pyenv Python >= ${MIN_PYTHON_VERSION} found; will install ${chosen_ver}..."
                run_cmd "$PYENV_BIN" install -s "$chosen_ver"
            fi
        fi

        local current_global
        current_global="$("$PYENV_BIN" global 2>/dev/null | head -n 1 || true)"
        if [[ "$current_global" != "$chosen_ver" ]]; then
            log_info "Setting pyenv global Python to ${chosen_ver}..."
            run_cmd "$PYENV_BIN" global "$chosen_ver"
        else
            log_info "pyenv global is already ${chosen_ver}."
        fi

        run_cmd "$PYENV_BIN" rehash
        if [[ "$DRY_RUN" -eq 1 ]]; then
            PYTHON_BIN="$PYENV_ROOT/versions/${chosen_ver}/bin/python3"
            [[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="$(command -v python3 || echo python3)"
        else
            PYTHON_BIN="$("$PYENV_BIN" which python3)"
        fi
        log_ok "Python configured via pyenv: ${chosen_ver} (${PYTHON_BIN})"
        return 0
    fi

    # Fallback: system python3
    log_warn "pyenv not found; checking system python3..."
    if ! command -v python3 >/dev/null 2>&1; then
        log_error "python3 not found. Please install pyenv (https://github.com/pyenv/pyenv) or Python >= 3.10."
        exit 1
    fi

    PYTHON_BIN="$(command -v python3)"
    local sys_ver
    sys_ver="$("$PYTHON_BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
    if ! version_ge "$sys_ver" "$MIN_PYTHON_VERSION"; then
        log_error "System python3 (${sys_ver}) < ${MIN_PYTHON_VERSION}, and pyenv is not installed."
        log_error "Install pyenv first, then re-run this script."
        exit 1
    fi
    log_ok "Using system Python ${sys_ver} (${PYTHON_BIN})."
}

resolve_sdk_dir() {
    if [[ -n "$SDK_DIR" ]]; then
        return 0
    fi
    local cfg="$HOME/.mcx-cli/config.json"
    if [[ -f "$cfg" && -x "$PYTHON_BIN" ]]; then
        SDK_DIR="$("$PYTHON_BIN" -c '
import json, pathlib
p = pathlib.Path.home() / ".mcx-cli" / "config.json"
try:
    data = json.loads(p.read_text(encoding="utf-8"))
    sdk = data.get("default_sdk") or ""
    if sdk:
        print(sdk)
except Exception:
    pass
' 2>/dev/null || true)"
    fi
}

step_3_python_packages() {
    log_info "Step 3/10: Installing Python packages (pip, west, PyYAML)..."

    local req_file=""
    local base_req_file=""
    if [[ "$INSTALL_SDK_REQS" -eq 1 ]]; then
        resolve_sdk_dir
        if [[ -n "$SDK_DIR" ]]; then
            if [[ -f "${SDK_DIR%/}/mcuxsdk/scripts/requirements.txt" ]]; then
                req_file="${SDK_DIR%/}/mcuxsdk/scripts/requirements.txt"
                base_req_file="${SDK_DIR%/}/mcuxsdk/scripts/requirements-base.txt"
            elif [[ -f "${SDK_DIR%/}/scripts/requirements.txt" ]]; then
                req_file="${SDK_DIR%/}/scripts/requirements.txt"
                base_req_file="${SDK_DIR%/}/scripts/requirements-base.txt"
            else
                log_warn "No requirements.txt found under SDK_DIR=${SDK_DIR}; skipping SDK pip requirements."
            fi
        else
            log_info "No SDK directory specified or cached in ~/.mcx-cli/config.json; skipping SDK requirements.txt."
        fi
    else
        log_info "Skipping SDK requirements.txt by default (pass --install-sdk-reqs to enable)."
    fi

    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] ${PYTHON_BIN} -m pip install --upgrade pip"
        log_info "[DRY-RUN] ${PYTHON_BIN} -m pip install west PyYAML"
        if [[ -n "$req_file" ]]; then
            log_info "[DRY-RUN] ${PYTHON_BIN} -m pip install -r ${req_file}"
        fi
        return 0
    fi

    "$PYTHON_BIN" -m pip install --upgrade pip
    "$PYTHON_BIN" -m pip install west PyYAML

    if [[ -n "$req_file" ]]; then
        log_info "Installing SDK Python requirements from ${req_file}..."
        if ! "$PYTHON_BIN" -m pip install -r "$req_file"; then
            if [[ -f "$base_req_file" ]]; then
                log_warn "Full requirements.txt failed; falling back to ${base_req_file}..."
                "$PYTHON_BIN" -m pip install -r "$base_req_file"
            else
                log_error "Failed to install ${req_file} and no requirements-base.txt fallback exists."
                exit 1
            fi
        fi
    fi

    if [[ "$USE_PYENV" -eq 1 ]]; then
        "$PYENV_BIN" rehash
    fi
    log_ok "Python packages ready (west=$("$PYTHON_BIN" -m west --version 2>&1))."
}

step_4_cmake() {
    log_info "Step 4/10: Checking CMake >= ${MIN_CMAKE_VERSION} and < ${MAX_CMAKE_VERSION} (target: ${PREFIX_BIN}/cmake)..."

    local current_cmake=""
    if [[ -x "${PREFIX_BIN}/cmake" ]]; then
        current_cmake="${PREFIX_BIN}/cmake"
    elif command -v cmake >/dev/null 2>&1; then
        current_cmake="$(command -v cmake)"
    fi

    if [[ -n "$current_cmake" ]]; then
        local cmake_ver
        cmake_ver="$("$current_cmake" --version 2>/dev/null | awk 'NR==1 {print $3}' || echo "0.0.0")"
        if version_ge "$cmake_ver" "$MIN_CMAKE_VERSION" && ! version_ge "$cmake_ver" "$MAX_CMAKE_VERSION"; then
            log_ok "CMake ${cmake_ver} already satisfies >= ${MIN_CMAKE_VERSION} and < ${MAX_CMAKE_VERSION} (${current_cmake})."
            return 0
        fi
        log_info "Found CMake ${cmake_ver} at ${current_cmake} (expected >= ${MIN_CMAKE_VERSION} and < ${MAX_CMAKE_VERSION}); installing CMake ${CMAKE_VERSION}..."
    fi

    local cmake_arch=""
    case "$(uname -m)" in
        x86_64)        cmake_arch="linux-x86_64" ;;
        aarch64|arm64) cmake_arch="linux-aarch64" ;;
        *)             cmake_arch="" ;;
    esac

    local prebuilt_tar="cmake-${CMAKE_VERSION}-${cmake_arch}.tar.gz"
    local prebuilt_url="https://github.com/Kitware/CMake/releases/download/v${CMAKE_VERSION}/${prebuilt_tar}"
    local source_tar="cmake-${CMAKE_VERSION}.tar.gz"
    local source_url="https://github.com/Kitware/CMake/releases/download/v${CMAKE_VERSION}/${source_tar}"

    if [[ "$DRY_RUN" -eq 1 ]]; then
        if [[ "$CMAKE_FROM_SOURCE" -eq 0 && -n "$cmake_arch" ]]; then
            log_info "[DRY-RUN] Download ${prebuilt_url} -> ${BUILD_TMP_DIR}/cmake && extract to ${INSTALL_PREFIX} (fallback to source build if prebuilt fails)"
        else
            log_info "[DRY-RUN] Download ${source_url} -> ${BUILD_TMP_DIR}/cmake && ./bootstrap --prefix=${INSTALL_PREFIX} --parallel=\$(nproc) && make -j\$(nproc) && make install"
        fi
        return 0
    fi

    ensure_build_tmp
    mkdir -p "${BUILD_TMP_DIR}/cmake"
    run_privileged "$INSTALL_PREFIX" mkdir -p "$INSTALL_PREFIX"

    local installed_prebuilt=0
    if [[ "$CMAKE_FROM_SOURCE" -eq 0 && -n "$cmake_arch" ]]; then
        log_info "Downloading prebuilt CMake ${CMAKE_VERSION} (${cmake_arch}) from GitHub..."
        if (
            cd "${BUILD_TMP_DIR}/cmake" \
            && wget -q --show-progress "$prebuilt_url" -O "$prebuilt_tar" \
            && run_privileged "$INSTALL_PREFIX" tar -xzf "$prebuilt_tar" --strip-components=1 -C "$INSTALL_PREFIX"
        ); then
            installed_prebuilt=1
        else
            log_warn "Prebuilt CMake download/extract failed; falling back to source build..."
        fi
    fi

    if [[ "$installed_prebuilt" -eq 0 ]]; then
        log_info "Building CMake ${CMAKE_VERSION} from source in ${BUILD_TMP_DIR}/cmake..."
        (
            cd "${BUILD_TMP_DIR}/cmake" \
            && wget -q --show-progress "$source_url" -O "$source_tar" \
            && tar -xf "$source_tar" \
            && cd "cmake-${CMAKE_VERSION}" \
            && ./bootstrap --prefix="$INSTALL_PREFIX" --parallel="$(nproc)" \
            && make -j"$(nproc)" \
            && run_privileged "$INSTALL_PREFIX" make install
        )
    fi

    log_ok "Installed CMake $("${PREFIX_BIN}/cmake" --version | head -n 1) to ${PREFIX_BIN}/cmake."

    local resolved_cmake=""
    resolved_cmake="$(command -v cmake 2>/dev/null || true)"
    if [[ -n "$resolved_cmake" && "$resolved_cmake" != "${PREFIX_BIN}/cmake" ]]; then
        log_warn "Another cmake at ${resolved_cmake} shadows ${PREFIX_BIN}/cmake (if installed via pip, consider: ${PYTHON_BIN} -m pip uninstall -y cmake)."
    fi
}

step_5_ninja() {
    log_info "Step 5/10: Checking Ninja >= ${MIN_NINJA_VERSION} (target: ${PREFIX_BIN}/ninja)..."

    local current_ninja=""
    if [[ -x "${PREFIX_BIN}/ninja" ]]; then
        current_ninja="${PREFIX_BIN}/ninja"
    elif command -v ninja >/dev/null 2>&1; then
        current_ninja="$(command -v ninja)"
    fi

    if [[ -n "$current_ninja" ]]; then
        local ninja_ver
        ninja_ver="$("$current_ninja" --version 2>/dev/null || echo "0.0.0")"
        if version_ge "$ninja_ver" "$MIN_NINJA_VERSION"; then
            log_ok "Ninja ${ninja_ver} already satisfies >= ${MIN_NINJA_VERSION} (${current_ninja})."
            return 0
        fi
        log_info "Found Ninja ${ninja_ver} (< ${MIN_NINJA_VERSION}); upgrading to ${NINJA_VERSION}..."
    fi

    local url="https://github.com/ninja-build/ninja/releases/download/v${NINJA_VERSION}/${NINJA_ASSET}"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] Download ${url} -> ${BUILD_TMP_DIR}/ninja && install -m 0755 ninja ${PREFIX_BIN}/ninja"
        return 0
    fi

    ensure_build_tmp
    mkdir -p "${BUILD_TMP_DIR}/ninja"
    (
        cd "${BUILD_TMP_DIR}/ninja"
        wget -q "$url" -O "${NINJA_ASSET}"
        unzip -oq "${NINJA_ASSET}"
        run_privileged "$PREFIX_BIN" mkdir -p "$PREFIX_BIN"
        run_privileged "$PREFIX_BIN" install -m 0755 ninja "${PREFIX_BIN}/ninja"
    )
    log_ok "Installed Ninja $("${PREFIX_BIN}/ninja" --version) to ${PREFIX_BIN}/ninja."
}

step_6_armgcc() {
    log_info "Step 6/10: Checking Arm GNU Toolchain ${ARMGCC_VERSION} (target: ${ARMGCC_DIR})..."

    if [[ -x "${ARMGCC_DIR}/bin/arm-none-eabi-gcc" ]]; then
        log_ok "Arm GNU Toolchain already installed: $("${ARMGCC_DIR}/bin/arm-none-eabi-gcc" --version | head -n 1)"
        return 0
    fi

    local tarball="arm-gnu-toolchain-${ARMGCC_VERSION}-${HOST_ARCH}-arm-none-eabi.tar.xz"
    local url="https://developer.arm.com/-/media/Files/downloads/gnu/${ARMGCC_VERSION}/binrel/${tarball}"

    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] Download ${url} -> ${BUILD_TMP_DIR}/${tarball} && extract to ${TOOLCHAIN_DIR}"
        return 0
    fi

    ensure_build_tmp
    mkdir -p "$TOOLCHAIN_DIR"
    log_info "Downloading ${tarball}..."
    wget -q --show-progress "$url" -O "${BUILD_TMP_DIR}/${tarball}"
    log_info "Extracting ${tarball} into ${TOOLCHAIN_DIR}..."
    tar -xf "${BUILD_TMP_DIR}/${tarball}" -C "$TOOLCHAIN_DIR"
    rm -f "${BUILD_TMP_DIR}/${tarball}"

    log_ok "Installed: $("${ARMGCC_DIR}/bin/arm-none-eabi-gcc" --version | head -n 1)"
}

step_7_ruby_and_gems() {
    log_info "Step 7/10: Checking Ruby >= ${MIN_RUBY_VERSION} and required gems (prefix: ${INSTALL_PREFIX})..."

    local ruby_bin=""
    if [[ -x "${PREFIX_BIN}/ruby" ]]; then
        ruby_bin="${PREFIX_BIN}/ruby"
    elif command -v ruby >/dev/null 2>&1; then
        ruby_bin="$(command -v ruby)"
    fi

    local need_build_ruby=1
    if [[ -n "$ruby_bin" ]]; then
        local ruby_ver
        ruby_ver="$("$ruby_bin" -e 'print RUBY_VERSION' 2>/dev/null || echo "0.0.0")"
        if version_ge "$ruby_ver" "$MIN_RUBY_VERSION"; then
            log_ok "Ruby ${ruby_ver} already satisfies >= ${MIN_RUBY_VERSION} (${ruby_bin})."
            need_build_ruby=0
        else
            log_info "Found Ruby ${ruby_ver} (< ${MIN_RUBY_VERSION}); will build Ruby ${RUBY_VERSION} in ${BUILD_TMP_DIR}..."
        fi
    fi

    if [[ "$need_build_ruby" -eq 1 ]]; then
        local yaml_url="https://pyyaml.org/download/libyaml/yaml-${LIBYAML_VERSION}.tar.gz"
        local ruby_url="https://cache.ruby-lang.org/pub/ruby/${RUBY_VERSION%.*}/ruby-${RUBY_VERSION}.tar.gz"

        if [[ "$DRY_RUN" -eq 1 ]]; then
            log_info "[DRY-RUN] Build libyaml ${LIBYAML_VERSION} in ${BUILD_TMP_DIR} -> ${INSTALL_PREFIX}"
            log_info "[DRY-RUN] Build Ruby ${RUBY_VERSION} in ${BUILD_TMP_DIR} -> ${INSTALL_PREFIX}"
        else
            ensure_build_tmp
            run_privileged "$INSTALL_PREFIX" mkdir -p "$INSTALL_PREFIX"

            log_info "Building libyaml ${LIBYAML_VERSION} in ${BUILD_TMP_DIR}..."
            (
                cd "$BUILD_TMP_DIR"
                wget -q "$yaml_url" -O "yaml-${LIBYAML_VERSION}.tar.gz"
                tar -xf "yaml-${LIBYAML_VERSION}.tar.gz"
                cd "yaml-${LIBYAML_VERSION}"
                ./configure --prefix="$INSTALL_PREFIX"
                make -j"$(nproc)"
                run_privileged "$INSTALL_PREFIX" make install
            )

            log_info "Building Ruby ${RUBY_VERSION} in ${BUILD_TMP_DIR}..."
            (
                cd "$BUILD_TMP_DIR"
                wget -q "$ruby_url" -O "ruby-${RUBY_VERSION}.tar.gz"
                tar -xf "ruby-${RUBY_VERSION}.tar.gz"
                cd "ruby-${RUBY_VERSION}"
                ./configure --prefix="$INSTALL_PREFIX" --with-libyaml-dir="$INSTALL_PREFIX" --disable-install-doc
                make -j"$(nproc)"
                run_privileged "$INSTALL_PREFIX" make install
            )

            if [[ "$INSTALL_PREFIX" == "/usr/local" || "$INSTALL_PREFIX" == "/usr" ]]; then
                run_privileged "/etc/ld.so.cache" ldconfig || true
            fi
            ruby_bin="${PREFIX_BIN}/ruby"
            log_ok "Installed Ruby $("$ruby_bin" -v) to ${PREFIX_BIN}/ruby."
        fi
    fi

    local gem_bin=""
    if [[ -n "$ruby_bin" ]]; then
        gem_bin="$(dirname "$ruby_bin")/gem"
    else
        gem_bin="${PREFIX_BIN}/gem"
    fi

    local required_gems=(deep_merge nokogiri logger psych)
    local missing_gems=()
    local g
    if [[ "$DRY_RUN" -eq 1 && ! -x "$gem_bin" ]]; then
        log_info "[DRY-RUN] ${gem_bin} install --no-document ${required_gems[*]}"
        return 0
    fi

    for g in "${required_gems[@]}"; do
        if ! "$gem_bin" list -i "^${g}$" >/dev/null 2>&1; then
            missing_gems+=("$g")
        fi
    done

    if [[ ${#missing_gems[@]} -eq 0 ]]; then
        log_ok "All required Ruby gems (${required_gems[*]}) are installed."
    else
        log_info "Installing missing Ruby gems: ${missing_gems[*]}..."
        local gem_dir
        gem_dir="$("$ruby_bin" -e 'print Gem.default_dir')"
        (
            cd "$HOME"
            run_privileged "$gem_dir" "$gem_bin" install --no-document "${missing_gems[@]}"
        )
        log_ok "Installed Ruby gems: ${missing_gems[*]}."
    fi
}

step_8_bashrc() {
    log_info "Step 8/10: Checking ~/.bashrc environment exports..."
    local bashrc="$HOME/.bashrc"

    if [[ -f "$bashrc" ]] && grep -q 'ARMGCC_DIR=' "$bashrc"; then
        log_ok "${bashrc} already contains ARMGCC_DIR configuration."
        return 0
    fi

    local path_line="export PATH=\"\$HOME/.pyenv/shims:${PREFIX_BIN}:\$ARMGCC_DIR/bin:\$HOME/.local/bin:\$PATH\""
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] Append ARMGCC_DIR=${ARMGCC_DIR} and PATH exports to ${bashrc}"
        return 0
    fi

    touch "$bashrc"
    {
        printf '\n# MCUXpresso WSL2 Toolchain & Tools\n'
        printf 'export ARMGCC_DIR="%s"\n' "$ARMGCC_DIR"
        printf '%s\n' "$path_line"
    } >> "$bashrc"
    log_ok "Appended ARMGCC_DIR and PATH exports to ${bashrc}."
}

step_9_deploy_mcx_cli() {
    if [[ -f "${REPO_ROOT}/pyproject.toml" ]]; then
        log_info "Step 9/10: Installing mcx-cli package via pip from ${REPO_ROOT}..."
        if [[ "$DRY_RUN" -eq 1 ]]; then
            log_info "[DRY-RUN] ${PYTHON_BIN} -m pip install ${REPO_ROOT}"
            return 0
        fi
        "$PYTHON_BIN" -m pip install "$REPO_ROOT"
    else
        log_info "Step 9/10: Ensuring mcx-cli package is installed in ${PYTHON_BIN}..."
        if "$PYTHON_BIN" -c "import mcx_cli" >/dev/null 2>&1; then
            log_ok "mcx-cli is already installed in ${PYTHON_BIN}."
            return 0
        fi
        if [[ "$DRY_RUN" -eq 1 ]]; then
            log_info "[DRY-RUN] ${PYTHON_BIN} -m pip install -U mcx-cli"
            return 0
        fi
        "$PYTHON_BIN" -m pip install -U mcx-cli
    fi

    if [[ "$USE_PYENV" -eq 1 ]]; then
        "$PYENV_BIN" rehash
    fi
    log_ok "Installed mcx-cli via pip."
}

step_10_verify() {
    log_info "Step 10/10: Running environment verification..."
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log_info "[DRY-RUN] Would verify python3, west, cmake, ninja, arm-none-eabi-gcc, ruby, gems, and mcx-cli --check."
        return 0
    fi

    export ARMGCC_DIR
    export PATH="$HOME/.pyenv/shims:${PREFIX_BIN}:${ARMGCC_DIR}/bin:$HOME/.local/bin:$PATH"

    log_info "python3           : $(command -v python3) ($(python3 --version 2>&1))"
    log_info "west              : $(python3 -m west --version 2>&1)"
    log_info "cmake             : $(command -v cmake) ($(cmake --version | head -n 1))"
    log_info "ninja             : $(command -v ninja) ($(ninja --version))"
    log_info "arm-none-eabi-gcc : $(command -v arm-none-eabi-gcc) ($(arm-none-eabi-gcc --version | head -n 1))"
    log_info "ruby              : $(command -v ruby) ($(ruby --version))"
    log_info "mcx-cli           : $(command -v mcx-cli)"

    if command -v mcx-cli >/dev/null 2>&1; then
        mcx-cli --check
    fi
    log_ok "Setup completed. Run 'source ~/.bashrc' in existing shells to apply PATH changes."
}

main() {
    parse_args "$@"
    step_1_system_deps
    step_2_python_pyenv
    step_3_python_packages
    step_4_cmake
    step_5_ninja
    step_6_armgcc
    step_7_ruby_and_gems
    step_8_bashrc
    step_9_deploy_mcx_cli
    step_10_verify
}

main "$@"
