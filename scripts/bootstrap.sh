#!/usr/bin/env bash
# Version: 3.4.215
# =============================================================================
# Aerodrome — Curl Install Bootstrap
# =============================================================================
#
# Headline command:
#   bash <(curl -fsSL https://install.aerodromeadsb.com)
#
# Local testing (offline install from a release zip already on disk):
#   bash scripts/bootstrap.sh --from-zip ~/Downloads/aerodrome-vX.Y.Z.zip --prefix /tmp/ad
#
# Flags:
#   --prefix <path>        The install directory itself (default: /opt/aerodrome).
#                          It must be new, or an empty folder you can write
#                          to; system and home folders, and paths containing
#                          " \ $ %, a control character (tab, newline) or a
#                          trailing space, are refused (inner spaces are fine)
#   --version <vX.Y.Z>     Pin to a specific release (default: latest)
#   --from-zip <path>      Skip GitHub fetch; install from a local zip
#   --allow-unsigned       Install a release that isn't signed: a version
#                          before 3.4.213, or a zip you built yourself
#   --receiver-ip <ip>     ADS-B receiver IP (skips prompt)
#   --receiver-port <n>    ADS-B receiver port (skips prompt; default 8080)
#   --lat <n>              Receiver latitude (skips prompt)
#   --lon <n>              Receiver longitude (skips prompt)
#   --distance-unit <u>    mi / nmi / km (skips prompt; default mi)
#   --timezone <tz>        IANA tz name (skips prompt; default: system)
#   --force                Bypass OS-compat warning on unrecognized distros
#   -y, --yes              Accept all defaults non-interactively (needs
#                          --receiver-ip or --demo)
#   -h, --help             Show this help and exit
#
# What this script does:
#   1. Detects OS (Debian-family check, three-tier behavior)
#   2. Refuses if Aerodrome is already installed (points at in-app updater),
#      and never deletes or takes over an existing folder
#   3. Verifies/installs prereqs (curl, unzip, sha256sum, python3, python3-venv)
#   4. Resolves install version via GitHub Releases API (or --version, or --from-zip)
#   5. Downloads release zip + .sha256, verifies checksum and signature
#   6. Extracts to <prefix>
#   7. Prompts for the bare-minimum config (or reads flags) and patches config.yaml
#   8. Hands off to the bundled install.sh for venv + systemd + sudoers work
#   9. Prints the web UI URL
#
# Structure: everything is a function definition until the LAST line, which
# runs main() inside a { …; } group that bash parses whole before running it.
# A download cut short therefore never runs a partial script.
# Read-only test hooks: AERODROME_BOOTSTRAP_OS_RELEASE (default
# /etc/os-release), AERODROME_BOOTSTRAP_UNIT (default
# /etc/systemd/system/aerodrome.service), AERODROME_BOOTSTRAP_SOURCE_ONLY=1
# (define the functions, don't run main).
#
# =============================================================================

set -euo pipefail

# ---------------------------------------------------------------------------
# Style
# ---------------------------------------------------------------------------
GREEN='\033[32m\033[1m'
RED='\033[31m\033[1m'
CYAN='\033[36m\033[1m'
YELLOW='\033[33m\033[1m'
DIM='\033[2m'
RESET='\033[0m'

REPO="preston-peterson/aerodrome"
RAW_BASE="https://raw.githubusercontent.com/${REPO}"
API_BASE="https://api.github.com/repos/${REPO}"

OS_RELEASE="${AERODROME_BOOTSTRAP_OS_RELEASE:-/etc/os-release}"
AERODROME_UNIT="${AERODROME_BOOTSTRAP_UNIT:-/etc/systemd/system/aerodrome.service}"

show_help() {
    # v3.0.3: literal heredoc instead of `sed "$0"`. The previous
    # implementation worked when invoked as a saved file (./bootstrap.sh
    # --help) but silently produced no output when invoked via process
    # substitution (bash <(curl -fsSL https://install.aerodromeadsb.com)
    # --help) — in that path, "$0" is /dev/fd/63, a file descriptor bash
    # has already consumed reading the script body, so the sed read from
    # an empty FD and exit 0 returned silently. Heredoc is invocation-
    # path-agnostic. If the canonical install URL or flags change, edit
    # both this block AND the top-of-file comment block above; they are
    # intentional duplicates so the user-facing help and the source-
    # reading reader see the same thing.
    cat <<'EOF'
Aerodrome — Curl Install Bootstrap

Headline command:
  bash <(curl -fsSL https://install.aerodromeadsb.com)

Local testing:
  bash scripts/bootstrap.sh --from-zip ~/Downloads/aerodrome-vX.Y.Z.zip --prefix /tmp/ad

Flags:
  --prefix <path>        The install directory itself (default: /opt/aerodrome).
                         Files go directly INTO it, so it must be new or an
                         empty folder you can write to. System and home
                         folders are refused (use e.g. --prefix ~/aerodrome),
                         and so are paths containing " \ $ %, a control
                         character (tab, newline) or a trailing space (spaces
                         inside the path are fine). While SELinux is
                         enforcing, any folder inside a home folder is
                         refused too: the service couldn't start there.
                         Pre-v3.3.0 default was ~/aerodrome; override
                         with --prefix ~/aerodrome to restore that layout.
  --version <vX.Y.Z>     Pin to a specific release (default: latest)
  --from-zip <path>      Skip GitHub fetch; install from a local zip
  --allow-unsigned       Install a release that isn't signed: a version
                         before 3.4.213, or a zip you built yourself
  --demo                 Install in demo mode with simulated aircraft data
                         (skips receiver prompts; uses synthetic feeder)
  --receiver-ip <ip>     ADS-B receiver IP (skips prompt)
  --receiver-port <n>    ADS-B receiver port (skips prompt; default 8080)
  --lat <n>              Receiver latitude (skips prompt)
  --lon <n>              Receiver longitude (skips prompt)
  --distance-unit <u>    mi / nmi / km (skips prompt; default mi)
  --timezone <tz>        IANA tz name (skips prompt; default: system)
  --force                Bypass OS-compat warning on unrecognized distros
                         (any distro with apt-get, dnf, pacman or zypper)
  -y, --yes              Accept all defaults non-interactively (needs
                         --receiver-ip or --demo)
  -h, --help             Show this help and exit

What this script does:
  1. Detects OS (Debian-family check, three-tier behavior)
  2. Refuses if Aerodrome is already installed (points at in-app updater),
     and never deletes or takes over an existing folder
  3. Verifies/installs prereqs (curl, unzip, sha256sum, python3, python3-venv)
  4. Resolves install version via GitHub Releases API (or --version, or --from-zip)
  5. Downloads release zip + .sha256, verifies checksum and signature
  6. Extracts to <prefix>
  7. Prompts for the bare-minimum config (or reads flags) and patches config.yaml
  8. Hands off to the bundled install.sh for venv + systemd + sudoers work
  9. Prints the web UI URL
EOF
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
log_step() { echo -e "${CYAN}[$1]${RESET} $2"; }
log_ok()   { echo -e "  ${GREEN}✓${RESET} $1"; }
log_warn() { echo -e "  ${YELLOW}⚠${RESET}  $1"; }
log_err()  { echo -e "  ${RED}✗${RESET} $1" >&2; }
log_info() { echo -e "  ${DIM}·${RESET} $1"; }

# need_val <args left> <flag> <value> — a value flag must have a value (and
# not swallow the next flag, e.g. `--prefix --yes`).
need_val() {
    if [ "$1" -lt 2 ] || [[ "$3" == --* ]]; then
        echo -e "${RED}$2 needs a value${RESET}" >&2
        echo "Run with --help for usage" >&2
        exit 1
    fi
}

# Read with default. If ASSUME_YES, take the default silently.
ask_default() {
    local prompt="$1" default="$2" __resultvar="$3"
    local input=""
    if [ "$ASSUME_YES" = true ]; then
        printf -v "$__resultvar" '%s' "$default"
        return 0
    fi
    if [ -n "$default" ]; then
        read -r -p "  $prompt [$default]: " input
    else
        read -r -p "  $prompt: " input
    fi
    if [ -z "$input" ]; then
        printf -v "$__resultvar" '%s' "$default"
    else
        printf -v "$__resultvar" '%s' "$input"
    fi
}

# v3.2.0: multi-distro support. Detect the package manager family and load
# its install commands + translated package names. The four tier-1 families
# proceed silently; anything else falls to tier-2 (best-effort) if systemctl
# is present, or tier-3 (hard refuse) if not. pkg_detect() is byte-identical
# in install.sh (checked on every release by scripts/check_installers.py).
pkg_detect() {
    local os_id="" os_like="" osr="${AERODROME_BOOTSTRAP_OS_RELEASE:-/etc/os-release}"
    if [ -r "$osr" ]; then
        eval "$(
            . "$osr"
            printf 'os_id=%q\nos_like=%q\n' "${ID:-}" "${ID_LIKE:-}"
        )"
    fi
    PKG_FAMILY=unknown
    case "$os_id" in
        debian|ubuntu|raspbian|linuxmint|pop|elementary|neon|kali|parrot)
            PKG_FAMILY=debian ;;
        fedora|rhel|centos|rocky|almalinux|amzn|ol)
            PKG_FAMILY=fedora ;;
        arch|manjaro|endeavouros|garuda|artix|cachyos)
            PKG_FAMILY=arch ;;
        opensuse*|sles|sled)
            PKG_FAMILY=opensuse ;;
        *)
            case " $os_like " in
                *" debian "*|*" ubuntu "*) PKG_FAMILY=debian ;;
                *" fedora "*|*" rhel "*|*" centos "*) PKG_FAMILY=fedora ;;
                *" arch "*) PKG_FAMILY=arch ;;
                *" suse "*|*" opensuse "*) PKG_FAMILY=opensuse ;;
            esac ;;
    esac
    # ID/ID_LIKE unrecognised but a known package manager is installed: use
    # its family so prerequisite installs can work. PKG_FAMILY_GUESSED tells
    # the caller it is a guess (the bootstrap still warns or needs --force).
    PKG_FAMILY_GUESSED=false
    if [ "$PKG_FAMILY" = unknown ]; then
        if   command -v apt-get >/dev/null 2>&1; then PKG_FAMILY=debian
        elif command -v dnf     >/dev/null 2>&1; then PKG_FAMILY=fedora
        elif command -v pacman  >/dev/null 2>&1; then PKG_FAMILY=arch
        elif command -v zypper  >/dev/null 2>&1; then PKG_FAMILY=opensuse
        fi
        if [ "$PKG_FAMILY" != unknown ]; then PKG_FAMILY_GUESSED=true; fi
    fi
    case "$PKG_FAMILY" in
        debian)
            # Never asks: debconf would otherwise try a dialog (and warn
            # over a non-tty ssh). No python3-pip: apt's recommends for it
            # are a C toolchain (~600 MB), and the venv brings its own pip.
            PKG_REFRESH_CMD="sudo apt-get update -qq"
            PKG_INSTALL_CMD="sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq"
            PKG_PYTHON3="python3"; PKG_PIP=""
            PKG_VENV="python3-venv"; PKG_CURL="curl"; PKG_UNZIP="unzip" ;;
        fedora)
            PKG_REFRESH_CMD=""
            PKG_INSTALL_CMD="sudo dnf install -y -q"
            PKG_PYTHON3="python3"; PKG_PIP="python3-pip"
            PKG_VENV=""; PKG_CURL="curl"; PKG_UNZIP="unzip" ;;
        arch)
            # -Syu in one step: a refresh followed by a separate -S is a
            # partial upgrade, which Arch doesn't support.
            PKG_REFRESH_CMD=""
            PKG_INSTALL_CMD="sudo pacman -Syu --needed --noconfirm"
            PKG_PYTHON3="python"; PKG_PIP="python-pip"
            PKG_VENV=""; PKG_CURL="curl"; PKG_UNZIP="unzip" ;;
        opensuse)
            PKG_REFRESH_CMD="sudo zypper --non-interactive refresh"
            PKG_INSTALL_CMD="sudo zypper --non-interactive install"
            PKG_PYTHON3="python3"; PKG_PIP="python3-pip"
            PKG_VENV=""; PKG_CURL="curl"; PKG_UNZIP="unzip" ;;
        *)
            PKG_REFRESH_CMD=""; PKG_INSTALL_CMD=""
            PKG_PYTHON3=""; PKG_PIP=""; PKG_VENV=""; PKG_CURL=""; PKG_UNZIP="" ;;
    esac
}
pkg_install() {
    local pkgs=() p
    for p in "$@"; do [ -n "$p" ] && pkgs+=("$p"); done
    [ "${#pkgs[@]}" -eq 0 ] && return 0
    [ -z "$PKG_INSTALL_CMD" ] && {
        echo "pkg_install: no install command for PKG_FAMILY=$PKG_FAMILY" >&2
        return 1
    }
    $PKG_INSTALL_CMD "${pkgs[@]}"
}
pkg_refresh() {
    [ -z "$PKG_REFRESH_CMD" ] && return 0
    $PKG_REFRESH_CMD
}

# latest_lookup_failed <HTTP status, 000 = no answer> <curl -D header dump>
# GitHub answers only so many unauthenticated API calls per hour from one
# public IP address — shared by every machine behind it, installed Aerodromes
# checking for updates included — then refuses with 403 and
# x-ratelimit-remaining: 0 (or 429), x-ratelimit-reset = when (epoch). Say
# that plainly: --version skips the API (downloads come from github.com).
latest_lookup_failed() {
    local code="$1" left reset when
    left="$(header_digits "$2" x-ratelimit-remaining)"
    reset="$(header_digits "$2" x-ratelimit-reset)"
    if [ "$code" = 429 ] || { [ "$code" = 403 ] && [ "$left" = 0 ]; }; then
        log_err "GitHub's hourly limit for this network is used up (HTTP $code)."
        {
            echo "    Every device that shares this network's public IP address counts"
            echo "    toward it, including an installed Aerodrome checking for updates."
            if [ -n "$reset" ] && when="$(date -d "@$reset" '+%H:%M %Z' 2>/dev/null)"; then
                echo "    It resets at $when."
            fi
            echo "    Re-run once it resets, or skip this lookup with --version vX.Y.Z — the"
            echo "    download itself comes from github.com and doesn't count toward the limit."
            echo "    Releases: https://github.com/${REPO}/releases"
        } >&2
        return 0
    fi
    if [ "$code" = 000 ]; then
        log_err "Failed to fetch latest release info from GitHub."
    else
        log_err "Failed to fetch latest release info from GitHub (HTTP $code)."
    fi
    log_err "Check network connectivity, or use --version vX.Y.Z to pin."
}
# header_digits <curl -D header dump> <lower-case name> — that header's value
# in the final reply (any case), digits only; empty when it has none or the
# dump is missing. (On stdin: awk would take a relative TMPDIR shaped like
# name=value for a variable assignment.)
header_digits() {
    awk -F': *' -v h="$2" '/^HTTP\// { v = "" } tolower($1) == h { v = $2 }
        END { gsub(/[^0-9]/, "", v); print v }' 2>/dev/null < "$1" || true
}

# --- Install directory guard -------------------------------------------------
# The prefix is the install directory ITSELF (files land directly in it) —
# not a parent dir like an autotools --prefix — so it must never be a system
# directory, the home directory, or an ancestor of either. It also ends up in
# systemd unit files, where " \ $ % have special meaning even inside quotes.
# Usage: prefix_refusal_reason <absolute path> -> prints the reason and
# returns 0 when the path must be refused; returns 1 (silent) when acceptable.
prefix_refusal_reason() {
    local p="$1" home
    home="$(realpath -m -- "${HOME:-/}")"
    # systemd also strips a trailing space/tab from a unit's values and can't
    # carry a control character (tab, CR, newline) in a path at all.
    case "$p" in
        *[\"\\\$%]*|*[[:cntrl:]]*|*[[:space:]])
            echo "it contains a character a systemd unit can't use (\" \\ \$ %, a control character such as a tab or newline, or a trailing space) — pick a path without them (spaces inside the path are fine)"
            return 0 ;;
    esac
    case "$p" in
        /*) ;;
        *)  echo "it is not an absolute path"; return 0 ;;
    esac
    [ "$p" = / ] && { echo "it is the filesystem root"; return 0; }
    case "$home/" in
        "$p"/*) echo "it is your home directory, or contains it"; return 0 ;;
    esac
    case "$p" in
        /*/*) ;;
        *)  echo "it is a top-level system directory"; return 0 ;;
    esac
    case "$p" in
        /proc/*|/sys/*|/dev/*|/run/*|/boot/*|/etc/*|/bin/*|/sbin/*|/lib/*|/lib32/*|/lib64/*|/libx32/*)
            echo "it is inside a system-managed directory"; return 0 ;;
    esac
    case "$p" in
        /usr/*/*|/var/*/*) ;;                      # deeper than /usr/X or /var/X: allowed unless listed below
        /usr/*|/var/*) echo "it is a system directory"; return 0 ;;
    esac
    case "$p" in
        /usr/local/bin|/usr/local/sbin|/usr/local/lib|/usr/local/lib64|/usr/local/libexec|\
        /usr/local/share|/usr/local/etc|/usr/local/include|/usr/local/src|/usr/local/games|/usr/local/man)
            echo "it is a system directory"; return 0 ;;
    esac
    return 1
}

# Normalise PREFIX and refuse dangerous targets. Checks BOTH the lexical path
# the unit file will name and the symlink-resolved path the files land in.
# Sets PREFIX to the lexical normal form (no ./, .., //, trailing /).
validate_prefix() {
    local raw="$1" lexical physical why p
    if [ -z "$raw" ]; then
        log_err "Refusing to install: --prefix is empty. Name the install directory, e.g. --prefix /opt/aerodrome"
        return 1
    fi
    raw="${raw/#\~/$HOME}"
    case "$raw" in /*) ;; *) raw="$(pwd)/$raw" ;; esac
    lexical="$(realpath -m -s -- "$raw")" || { log_err "Refusing to install: cannot normalise $raw"; return 1; }
    physical="$(realpath -m -- "$raw")"   || { log_err "Refusing to install: cannot resolve $raw"; return 1; }
    # GNU realpath keeps a leading "//" (POSIX leaves it implementation-defined);
    # squeeze it so "//" can't pass as something other than "/".
    lexical="/${lexical#"${lexical%%[!/]*}"}"
    physical="/${physical#"${physical%%[!/]*}"}"
    for p in "$lexical" "$physical"; do
        if why="$(prefix_refusal_reason "$p")"; then
            log_err "Refusing to install into $p: $why."
            log_err "Aerodrome installs directly INTO the prefix. Try: --prefix $(printf %q "${lexical%/}/aerodrome")"
            return 1
        fi
    done
    PREFIX="$lexical"
}

# --- SELinux home-folder guard ------------------------------------------------
# validate_prefix allows folders inside a home folder; enforcing SELinux then
# kills them at start: systemd runs services as init_t, which can't read
# inside a home folder (user_home_t), and the service ends "Failed to start".
# The enforce file says 1 under enforcing and 0 under permissive — permissive
# only logs the denials, so a home install works there and is not refused.
# $1 is the prefix; $2 (optional) an extra home folder on top of /home, /root
# and $HOME. AERODROME_SELINUX_ENFORCE stands in for the real enforce file in
# the tests. selinux_blocks_home() is byte-identical in install.sh (checked on
# every release by scripts/check_installers.py).
selinux_blocks_home() {
    local dir home
    [ "$(cat -- "${AERODROME_SELINUX_ENFORCE:-/sys/fs/selinux/enforce}" 2> /dev/null)" = 1 ] || return 1
    dir="$(realpath -m -- "$1")"
    for home in /home /root "${2:-}" "${HOME:-}"; do
        [ -n "$home" ] || continue
        home="$(realpath -m -- "$home")"
        [ "$home" = / ] && continue
        case "$dir/" in "$home"/*) return 0 ;; esac
    done
    return 1
}

# --- Existing-install check, without a pipeline ------------------------------
# install.sh always writes this exact unit path; systemd's own listing is the
# fallback for a unit installed elsewhere. Capture-then-match: never
# `cmd | grep -q`, whose early exit kills the writer with SIGPIPE — which
# pipefail turned into a random "not installed" (and a second install).
aerodrome_unit_registered() {
    [ -e "$AERODROME_UNIT" ] && return 0
    command -v systemctl >/dev/null 2>&1 || return 1
    local listing
    listing="$(systemctl list-unit-files --no-legend aerodrome.service 2>/dev/null)" || true
    [[ $'\n'"$listing" == *$'\n'aerodrome.service[[:space:]]* ]]
}
# WorkingDirectory= of the unit file ("" when absent). awk reads the file
# itself here (no pipe), so stopping at the first match is safe.
unit_working_dir() {
    [ -r "$AERODROME_UNIT" ] || return 0
    awk '/^WorkingDirectory=/ { sub(/^WorkingDirectory=/, ""); print; exit }' "$AERODROME_UNIT" 2>/dev/null || true
}

# How to remove a registered aerodrome.service and its permission rule by
# hand (when there is no uninstall.sh to run).
print_leftover_removal() {
    echo "      sudo systemctl disable --now aerodrome"
    echo "      sudo rm -f /etc/systemd/system/aerodrome.service /etc/sudoers.d/aerodrome \\"
    echo "                 /usr/local/libexec/aerodrome/aerodrome-helper"
    echo "      sudo systemctl daemon-reload"
    echo "    On a demo install, also: sudo systemctl disable --now aerodrome-synthetic-feeder"
    echo "    and: sudo rm -f /etc/systemd/system/aerodrome-synthetic-feeder.service"
}

# Cleanup on exit. The download tempdir (release zip, checksum, API response,
# extraction scratch) is always removed — nothing reads it after extraction.
# A partial install tree is never deleted: on failure it is left in place,
# with a pointer. Once install.sh has started it may have registered the
# service and its permission rule, so the pointer says how to undo those
# first (the folder's uninstall.sh) — deleting the folder alone leaves them.
COMPLETED=false
TMPDIR_BOOT=""
INSTALL_CREATED_BY_US=false
EXTRACTED=false
INSTALL_SH_STARTED=false
PREFIX=""
cleanup() {
    case "$TMPDIR_BOOT" in
        */aerodrome-bootstrap.*)
            # `|| log_warn`: under set -e a failed rm would abort the trap
            # before the partial-tree pointer below is printed.
            if [ -d "$TMPDIR_BOOT" ]; then
                rm -rf "$TMPDIR_BOOT" || log_warn "Could not remove temp dir $TMPDIR_BOOT"
            fi ;;
    esac
    if [ "$COMPLETED" = false ] && [ -d "$PREFIX" ]; then
        if [ "$INSTALL_CREATED_BY_US" = true ]; then
            local rm_cmd="rm -rf $(printf %q "$PREFIX")"
            case "$PREFIX" in "$HOME"/*) ;; *) rm_cmd="sudo $rm_cmd" ;; esac
            log_warn "Install incomplete — leaving partial tree at $PREFIX for inspection."
            if [ "$INSTALL_SH_STARTED" = true ]; then
                undo_service_hint
                log_warn "Then, if you want the folder gone: $rm_cmd"
            else
                log_warn "If you want it gone: $rm_cmd"
            fi
        elif [ "$EXTRACTED" = true ]; then
            log_warn "Install incomplete — the release files are in $PREFIX, a folder that"
            log_warn "existed before this run (it was left in place)."
            [ "$INSTALL_SH_STARTED" = true ] && undo_service_hint
            log_warn "Remove what you don't need by hand."
        fi
    fi
}
# Part of the cleanup pointer once install.sh has run.
undo_service_hint() {
    if [ -f "$PREFIX/uninstall.sh" ]; then
        log_warn "To undo it, first run:  bash $(printf %q "$PREFIX/uninstall.sh") --keep"
        log_warn "(it removes the service and its permission rule, and keeps your settings)."
    else
        log_warn "To undo it, first remove the service and its permission rule:"
        print_leftover_removal
    fi
}

main() {
# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
PREFIX="/opt/aerodrome"
VERSION="latest"
FROM_ZIP=""
RECV_IP=""
RECV_PORT="8080"
LAT=""
LON=""
DIST_UNIT="mi"
TIMEZONE=""
FORCE=false
ASSUME_YES=false
ALLOW_UNSIGNED=false
DEMO_MODE=false

# Track whether each value was supplied as a flag (skip the prompt) vs. left
# at default (still prompt, with the default offered).
RECV_IP_SET=false
RECV_PORT_SET=false
LAT_SET=false
LON_SET=false
DIST_UNIT_SET=false
TIMEZONE_SET=false
DEMO_MODE_SET=false

while [ $# -gt 0 ]; do
    case "$1" in
        --prefix)         need_val $# "$1" "${2-}"; PREFIX="$2"; shift 2 ;;
        --version)        need_val $# "$1" "${2-}"; VERSION="$2"; shift 2 ;;
        --from-zip)       need_val $# "$1" "${2-}"; FROM_ZIP="$2"; shift 2 ;;
        --demo)
            DEMO_MODE=true
            DEMO_MODE_SET=true
            # In demo mode, the receiver IP/port are the local synthetic
            # feeder. Set them now so the prompt-skip flags below are
            # already true; the user only gets asked for lat/lon.
            RECV_IP="127.0.0.1"
            RECV_IP_SET=true
            RECV_PORT="8080"
            RECV_PORT_SET=true
            shift ;;
        --receiver-ip)    need_val $# "$1" "${2-}"; RECV_IP="$2"; RECV_IP_SET=true; shift 2 ;;
        --receiver-port)  need_val $# "$1" "${2-}"; RECV_PORT="$2"; RECV_PORT_SET=true; shift 2 ;;
        --lat)            need_val $# "$1" "${2-}"; LAT="$2"; LAT_SET=true; shift 2 ;;
        --lon)            need_val $# "$1" "${2-}"; LON="$2"; LON_SET=true; shift 2 ;;
        --distance-unit)  need_val $# "$1" "${2-}"; DIST_UNIT="$2"; DIST_UNIT_SET=true; shift 2 ;;
        --timezone)       need_val $# "$1" "${2-}"; TIMEZONE="$2"; TIMEZONE_SET=true; shift 2 ;;
        --force)          FORCE=true; shift ;;
        --allow-unsigned) ALLOW_UNSIGNED=true; shift ;;
        -y|--yes)         ASSUME_YES=true; shift ;;
        -h|--help)        show_help; exit 0 ;;
        *)
            echo -e "${RED}Unknown option: $1${RESET}" >&2
            echo "Run with --help for usage" >&2
            exit 1
            ;;
    esac
done

# Refuse to run as root — install.sh will refuse anyway, fail fast here.
if [ "$(id -u)" = "0" ]; then
    echo -e "${RED}Don't run this script as root.${RESET}" >&2
    echo "It will use sudo only where strictly needed." >&2
    exit 1
fi

# Resolve PREFIX to a normalised absolute path (~ expanded) and refuse system
# and home folders — before the banner and before anything is downloaded.
validate_prefix "$PREFIX" || exit 1

# A prefix inside a home folder can't start as a service under enforcing
# SELinux (see selinux_blocks_home above). Refuse here too: nothing has been
# downloaded or created yet.
if selinux_blocks_home "$PREFIX"; then
    log_err "Refusing to install into $PREFIX: SELinux is enforcing here, and it doesn't let system services start programs inside a home folder."
    log_err "Leave out --prefix to install in /opt/aerodrome (the default), or pick a folder outside your home folder."
    exit 1
fi

# With --yes nobody answers the receiver prompt, and the IP is required: it
# used to loop forever there. Say so now, before anything is downloaded.
if [ "$ASSUME_YES" = true ] && [ "$RECV_IP_SET" = false ]; then
    log_err "--yes needs --receiver-ip <ip> (or --demo for simulated data):"
    log_err "nobody is there to answer the receiver prompt."
    exit 1
fi

# Without --yes the setup questions need a terminal. Piped in (`curl … | bash`)
# the script itself is stdin and every prompt would read end-of-file, ending
# the run after the download with a half-configured tree. Say so now.
if [ "$ASSUME_YES" != true ] && [ ! -t 0 ]; then
    log_err "No terminal to answer the setup questions. Run it as:"
    log_err "  bash <(curl -fsSL https://install.aerodromeadsb.com)"
    log_err "or add --yes --receiver-ip <ip> (or --yes --demo) to accept the defaults."
    exit 1
fi

trap cleanup EXIT

# ---------------------------------------------------------------------------
# Banner
# ---------------------------------------------------------------------------
echo ""
echo -e "${CYAN}╔══════════════════════════════════════════════╗${RESET}"
echo -e "${CYAN}║      Aerodrome — Install Bootstrap           ║${RESET}"
echo -e "${CYAN}╚══════════════════════════════════════════════╝${RESET}"
echo ""

# ---------------------------------------------------------------------------
# [1/7] OS detection (three-tier)
# ---------------------------------------------------------------------------
log_step "1/7" "Checking platform..."

OS_ID=""
OS_LIKE=""
OS_PRETTY=""
if [ -r "$OS_RELEASE" ]; then
    # v3.0.13: source /etc/os-release in a SUBSHELL, not the current
    # shell, so its variable definitions don't leak. /etc/os-release
    # uses shell syntax (NAME=, VERSION=, ID=, ID_LIKE=, VERSION_ID=,
    # PRETTY_NAME=, etc.), and on Ubuntu 24.04 the VERSION key holds
    # "24.04.4 LTS (Noble Numbat)". Dot-sourcing it directly here
    # silently clobbered the bootstrap's own VERSION="latest" arg
    # default (set at the top of the file), which made the step-4
    # version resolver fall into the else branch and try to download
    # aerodrome-v24.04.4 LTS (Noble Numbat).zip from a release tag
    # that, naturally, does not exist. Surfaced by a clean-VM dogfood
    # on Ubuntu 24.04 — exactly what dogfooding is for. Using a
    # subshell + printf '%q' + eval is the canonical pattern: %q
    # shell-quotes each value so values containing spaces, quotes,
    # parens (like "Noble Numbat") survive the round trip; eval
    # re-injects them as plain assignments into the parent shell.
    eval "$(
        . "$OS_RELEASE"
        printf 'OS_ID=%q\nOS_LIKE=%q\nOS_PRETTY=%q\n' \
            "${ID:-}" "${ID_LIKE:-}" "${PRETTY_NAME:-${ID:-unknown}}"
    )"
else
    OS_PRETTY="unknown"
fi

ARCH="$(uname -m)"
log_info "Detected: $OS_PRETTY ($ARCH)"

pkg_detect

# Tier 1: recognized family with a known package manager — proceed silently.
# A family guessed from the package manager alone is not "recognized".
recognized=false
case "$PKG_FAMILY" in
    debian|fedora|arch|opensuse) [ "$PKG_FAMILY_GUESSED" = true ] || recognized=true ;;
esac

if [ "$recognized" = true ]; then
    case "$PKG_FAMILY" in
        debian)   log_ok "Recognized Debian-family system" ;;
        fedora)   log_ok "Recognized Fedora/RHEL-family system" ;;
        arch)     log_ok "Recognized Arch-family system" ;;
        opensuse) log_ok "Recognized openSUSE/SUSE system" ;;
    esac
else
    # Tier 2/3: check capabilities. We require systemctl (no realistic
    # workaround for a service-managed app) plus a recognized package
    # manager. If both are present we proceed in best-effort mode; if
    # either is missing we hard-refuse.
    has_systemctl=false
    has_known_pkgmgr=false
    command -v systemctl >/dev/null 2>&1 && has_systemctl=true
    for cmd in apt-get dnf pacman zypper; do
        command -v "$cmd" >/dev/null 2>&1 && has_known_pkgmgr=true
    done

    if [ "$has_systemctl" = false ] || [ "$has_known_pkgmgr" = false ]; then
        log_err "Aerodrome's installer requires systemd (systemctl) and one of"
        log_err "apt-get, dnf, pacman, or zypper. Your system reports ID=${OS_ID:-unknown}."
        echo ""
        echo "  See docs/INSTALL.md for manual install steps on other distros."
        echo "  Browse the docs at: https://github.com/${REPO}/blob/main/docs/INSTALL.md"
        exit 1
    fi

    if [ "$FORCE" = true ]; then
        log_warn "Unrecognized distro (${OS_ID:-unknown}), but a known package manager and"
        log_warn "systemctl are present — continuing per --force"
    else
        log_warn "Aerodrome is tested on Debian/Ubuntu, Fedora/RHEL, Arch, and openSUSE."
        log_warn "Your system reports ID=${OS_ID:-unknown}, but a known package manager and"
        log_warn "systemctl are available, so the install will probably work."
        if [ "$ASSUME_YES" = true ]; then
            log_warn "Continuing anyway per --yes."
        else
            read -r -p "  Continue? [y/N] " reply || reply=""
            if [[ ! "$reply" =~ ^[Yy]$ ]]; then
                echo "Aborted."
                exit 0
            fi
        fi
    fi
fi

# ---------------------------------------------------------------------------
# [2/7] Existing-install detection — and never delete or take over a folder
# ---------------------------------------------------------------------------
log_step "2/7" "Checking for existing Aerodrome install..."

# Most reliable signal: the systemd unit
if aerodrome_unit_registered; then
    existing_dir="$(unit_working_dir)"
    existing_ver="?"
    if [ -n "$existing_dir" ] && [ -r "$existing_dir/VERSION" ]; then
        existing_ver="$(cat "$existing_dir/VERSION" 2>/dev/null || echo '?')"
    fi

    log_err "Aerodrome is already installed (v${existing_ver}${existing_dir:+ at $existing_dir})."
    echo ""
    if [ -n "$existing_dir" ] && [ -d "$existing_dir" ]; then
        echo "  To upgrade: open the web UI and use the Updates page"
        echo "             (Updates → Local update or GitHub update)"
        echo "  To start fresh: run uninstall.sh in the existing install directory first"
        echo "             (bash $(printf %q "$existing_dir/uninstall.sh"))"
    else
        # A service whose folder was deleted by hand (or a partial install):
        # there is no uninstall.sh left to run.
        if [ -n "$existing_dir" ]; then
            echo "  Its service is still registered, but its install folder ($existing_dir) no longer exists."
        else
            echo "  Its service is registered, but doesn't say which folder it runs from."
        fi
        echo "  To remove what is left (the service and its permission rule), run:"
        print_leftover_removal
        echo "  then re-run this installer."
    fi
    exit 1
fi

# An Aerodrome tree already at the prefix with no service — a partial
# install, a manual extract, or what `uninstall.sh --purge` leaves (it keeps
# the code).
if [ -e "$PREFIX/VERSION" ] && [ -e "$PREFIX/main.py" ]; then
    log_err "An Aerodrome tree is already at $PREFIX (v$(cat "$PREFIX/VERSION" 2>/dev/null || echo '?'))."
    echo ""
    echo "  To reinstall there, run ./install.sh inside it. To start fresh, move it"
    echo "  aside or remove it (copy out anything you want first), then re-run."
    exit 1
fi

# The prefix must be new, or an empty directory this account can already
# write: the installer never deletes a folder's contents and never takes
# over (chowns) a directory it didn't create.
PREFIX_PREEXISTED=false
if [ -e "$PREFIX" ] || [ -L "$PREFIX" ]; then
    if [ ! -d "$PREFIX" ]; then
        log_err "$PREFIX already exists and is not a directory."
        log_err "Pick a new path, e.g. --prefix $(printf %q "$(dirname "$PREFIX")/aerodrome")"
        exit 1
    fi
    # A folder this account can't list could hold anything (ls prints nothing
    # and fails): refuse it rather than take it for empty.
    if ! _prefix_ls="$(ls -A -- "$PREFIX" 2>/dev/null)"; then
        log_err "$PREFIX already exists and can't be listed by $(id -un) — pick a new path"
        log_err "(e.g. --prefix $(printf %q "$PREFIX/aerodrome"))."
        exit 1
    elif [ -n "$_prefix_ls" ]; then
        log_err "$PREFIX already exists, isn't empty, and isn't an Aerodrome install."
        log_err "The installer never deletes or takes over a folder. Use a new path"
        log_err "(e.g. --prefix $(printf %q "$PREFIX/aerodrome")), or empty it yourself first."
        exit 1
    fi
    if [ ! -w "$PREFIX" ] || [ ! -x "$PREFIX" ]; then
        _prefix_owner="$(stat -c %U -- "$PREFIX" 2>/dev/null || echo '?')"
        log_err "$PREFIX already exists and isn't writable by $(id -un) (owner: ${_prefix_owner})."
        log_err "The installer won't take over a directory it didn't create. Use a new path (e.g. --prefix $(printf %q "$PREFIX/aerodrome")),"
        if [ "$_prefix_owner" = "$(id -un)" ]; then
            log_err "or make it writable first:  chmod u+wx $(printf %q "$PREFIX")"
        else
            log_err "or make it yours first:  sudo chown $(id -u):$(id -g) $(printf %q "$PREFIX")"
        fi
        exit 1
    fi
    PREFIX_PREEXISTED=true
fi

log_ok "No existing install found"

# ---------------------------------------------------------------------------
# [3/7] Prereqs
# ---------------------------------------------------------------------------
log_step "3/7" "Checking prerequisites..."

# v3.2.0: use the family-aware abstraction. PKG_VENV is empty on
# fedora/arch/opensuse (venv is bundled into the python3 package);
# pkg_install skips empty args, so passing it unconditionally is safe.
NEED_PKGS=()
command -v curl       >/dev/null 2>&1 || NEED_PKGS+=("$PKG_CURL")
command -v unzip      >/dev/null 2>&1 || NEED_PKGS+=("$PKG_UNZIP")
# sha256sum is in coreutils on every supported family; coreutils is part
# of the base install on all four, so it's never actually missing. Skip.
command -v python3    >/dev/null 2>&1 || NEED_PKGS+=("$PKG_PYTHON3")

# venv may be a separate package (Debian-family) or built-in (others).
# Test whether the ensurepip module is importable; if not, add the venv
# package. On non-Debian families PKG_VENV is empty, in which case the
# python3 package itself needs (re)installing — but that's already in
# NEED_PKGS above if python3 was missing.
if command -v python3 >/dev/null 2>&1; then
    if ! python3 -c 'import ensurepip' 2>/dev/null; then
        [ -n "$PKG_VENV" ] && NEED_PKGS+=("$PKG_VENV")
    fi
else
    [ -n "$PKG_VENV" ] && NEED_PKGS+=("$PKG_VENV")
fi

if [ ${#NEED_PKGS[@]} -gt 0 ]; then
    log_info "Need to install: ${NEED_PKGS[*]}"
    log_info "Using: $PKG_INSTALL_CMD"
    if [ "$PKG_FAMILY" = arch ]; then
        log_info "(Arch: pacman -Syu brings the rest of the system up to date first; Arch doesn't support partial upgrades)"
    fi
    pkg_refresh
    pkg_install "${NEED_PKGS[@]}" >/dev/null
    log_ok "Prerequisites installed"
else
    log_ok "All prerequisites present"
fi

# Python version check (need 3.10+)
# v3.3.1: capture both stdout and stderr so we can show real errors
# when the interpreter is broken (not just "old"). Common case: a
# distro Python install with corrupt bytecode or broken site hooks
# fails every -c invocation, which previously surfaced as a
# misleading "version too old" message pointing at deadsnakes.
# (`|| _py_check_rc=$?`: under set -e a bare failing assignment would end
# the script before the diagnosis below could print.)
_py_check_rc=0
_py_check_out=$(python3 -c 'import sys; print("yes" if sys.version_info >= (3,10) else "no")' 2>&1) \
    || _py_check_rc=$?
if [ "$_py_check_rc" -ne 0 ] || [ "$_py_check_out" != "yes" ]; then
    # Two distinct failure modes:
    #   1. python3 -c failed entirely (broken install, stale bytecode,
    #      bad site-packages hook) — stderr probably has a traceback
    #   2. python3 -c succeeded but reported the wrong version
    _py_version_str=$(python3 --version 2>&1 || echo 'none')
    if [ "$_py_check_rc" -eq 0 ] && [ "$_py_check_out" = "no" ]; then
        # Case 2: interpreter ran fine, version is genuinely too old
        log_err "Python 3.10+ required; found $_py_version_str"
        echo ""
        echo "  On older Ubuntu/Debian releases you may need a newer python3 from"
        echo "  the deadsnakes PPA or a backport. See docs/INSTALL.md."
    else
        # Case 1: interpreter is broken (or python3 doesn't exist at all)
        log_err "Python interpreter is not working correctly"
        echo "  Reports version: $_py_version_str"
        echo ""
        echo "  Output from 'python3 -c ...':"
        echo "$_py_check_out" | sed 's/^/    /'
        echo ""
        echo "  This usually means a broken Python install — try reinstalling"
        echo "  Python via your distro's package manager. For example:"
        case "$PKG_FAMILY" in
            debian)   echo "    sudo apt-get install --reinstall python3" ;;
            fedora)   echo "    sudo dnf reinstall python3" ;;
            arch)     echo "    sudo pacman -S python" ;;
            opensuse) echo "    sudo zypper install --force python3" ;;
            *)        echo "    (use your distro's package manager to reinstall python3)" ;;
        esac
    fi
    exit 1
fi
log_ok "Python $(python3 --version | cut -d' ' -f2)"

# ---------------------------------------------------------------------------
# [4/7] Resolve release (latest from GitHub, or --version pin, or --from-zip)
# ---------------------------------------------------------------------------
log_step "4/7" "Resolving release..."

TMPDIR_BOOT="$(mktemp -d -t aerodrome-bootstrap.XXXXXX)"

if [ -n "$FROM_ZIP" ]; then
    if [ ! -r "$FROM_ZIP" ] || [ ! -f "$FROM_ZIP" ]; then
        log_err "--from-zip path not readable: $FROM_ZIP"
        exit 1
    fi
    FROM_ZIP="$(realpath -e -- "$FROM_ZIP")"
    log_ok "Using local zip: $FROM_ZIP"
    ZIP_FILE="$FROM_ZIP"       # unzipped in place — no copy into the temp dir
    # Try to extract the version from the zip's top-level directory name.
    # (awk reads the whole listing — no early exit on the right of a pipe.)
    RESOLVED_VER=$(unzip -l "$FROM_ZIP" 2>/dev/null \
        | awk '/aerodrome-v[0-9]+\.[0-9]+\.[0-9]+\/$/ && !f {print $NF; f=1}' \
        | sed -E 's|aerodrome-(v[0-9]+\.[0-9]+\.[0-9]+)/|\1|' \
        || true)
    [ -n "$RESOLVED_VER" ] || RESOLVED_VER="(unknown)"
    log_info "Version: $RESOLVED_VER"
    SKIP_CHECKSUM=true
else
    SKIP_CHECKSUM=false
    ZIP_FILE="$TMPDIR_BOOT/release.zip"
    if [ "$VERSION" = "latest" ]; then
        log_info "Querying GitHub Releases API for latest..."
        api_resp="$TMPDIR_BOOT/releases-latest.json"
        # No -f: an HTTP refusal (status code) must be told apart from no
        # answer at all (000: network or DNS) — see latest_lookup_failed.
        # Any 2xx reply is read, as with -f.
        api_code="$(curl -sSL -o "$api_resp" -D "$TMPDIR_BOOT/releases-latest.headers" \
            -w '%{http_code}' "$API_BASE/releases/latest")" || api_code=000
        case "$api_code" in
            2??) ;;
            *) latest_lookup_failed "$api_code" "$TMPDIR_BOOT/releases-latest.headers"
               exit 1 ;;
        esac
        # Extract tag_name without jq dependency; anything but a string value
        # prints nothing (sed -n …p). (`|| RESOLVED_VER=""`: when grep finds
        # nothing, pipefail fails the assignment — the message below is the
        # one to show, not a silent set -e exit.)
        RESOLVED_VER=$(grep -m1 '"tag_name"' "$api_resp" \
            | sed -nE 's/.*"tag_name"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p') || RESOLVED_VER=""
        if [ -z "$RESOLVED_VER" ]; then
            log_err "Could not read the latest version from GitHub's reply."
            log_err "Use --version vX.Y.Z to pin."
            exit 1
        fi
    else
        RESOLVED_VER="$VERSION"
        # Normalize: accept "v2.97.4" or "2.97.4"
        case "$RESOLVED_VER" in
            v*) ;;
            *)  RESOLVED_VER="v$RESOLVED_VER" ;;
        esac
    fi
    log_ok "Version: $RESOLVED_VER"

    # Download zip + .sha256
    ZIP_NAME="aerodrome-${RESOLVED_VER}.zip"
    DL_BASE="https://github.com/${REPO}/releases/download/${RESOLVED_VER}"
    log_info "Downloading $ZIP_NAME..."
    if ! curl -fSL --progress-bar -o "$TMPDIR_BOOT/release.zip" "$DL_BASE/$ZIP_NAME"; then
        log_err "Failed to download $ZIP_NAME from $DL_BASE/"
        log_err "Check that the version exists at: https://github.com/${REPO}/releases"
        exit 1
    fi
    log_ok "Downloaded $(du -h "$TMPDIR_BOOT/release.zip" | cut -f1)"

    log_info "Downloading $ZIP_NAME.sha256..."
    if ! curl -fsSL -o "$TMPDIR_BOOT/release.zip.sha256" "$DL_BASE/$ZIP_NAME.sha256"; then
        log_err "Failed to download checksum file. Refusing to proceed without verification."
        exit 1
    fi

    # Verify
    log_info "Verifying SHA256..."
    # On stdin: awk would take a relative TMPDIR shaped like name=value for
    # a variable assignment (mktemp keeps a relative TMPDIR relative).
    expected_sha=$(awk '{print $1}' < "$TMPDIR_BOOT/release.zip.sha256")
    actual_sha=$(sha256sum "$TMPDIR_BOOT/release.zip" | awk '{print $1}')
    if [ "$expected_sha" != "$actual_sha" ]; then
        log_err "SHA256 MISMATCH"
        log_err "  expected: $expected_sha"
        log_err "  actual:   $actual_sha"
        log_err "Refusing to install. The download is corrupt or has been tampered with."
        exit 1
    fi
    log_ok "SHA256 verified ($(echo "$actual_sha" | cut -c1-12)...)"
fi

# Unpack it in the temp folder — accept either "aerodrome-vX.Y.Z/..." wrapper or
# flat layout
log_info "Unpacking..."
extract_tmp="$TMPDIR_BOOT/extracted"
mkdir -p "$extract_tmp"
if ! unzip -q "$ZIP_FILE" -d "$extract_tmp"; then
    log_err "Could not unpack the release (see the unzip error above; often a full disk)."
    exit 1
fi

# Find the directory containing VERSION + main.py
src_root=""
if [ -f "$extract_tmp/VERSION" ] && [ -f "$extract_tmp/main.py" ]; then
    src_root="$extract_tmp"
else
    src_root="$(find "$extract_tmp" -mindepth 1 -maxdepth 2 -type d \
        \( -exec test -f '{}/VERSION' \; -a -exec test -f '{}/main.py' \; \) \
        -print -quit)"
fi
if [ -z "$src_root" ] || [ ! -d "$src_root" ]; then
    log_err "Could not locate Aerodrome tree inside the zip."
    exit 1
fi

# Is it the release the maintainer signed? Checked in the temp folder, before
# the install folder is created and before any of it runs. The program is a copy of
# release_signature.py (the zip's own copy can't vouch for the zip);
# test_release_signature.py keeps them identical.
log_info "Checking the release's signature..."
cat > "$TMPDIR_BOOT/release_signature.py" <<'RELEASE_SIGNATURE_PY'
"""Is this release tree the one the maintainer signed?

Every release ships two extra files at its top level:

  RELEASE-MANIFEST          the version and the sha256 of every file
  RELEASE-MANIFEST.minisig  a minisign signature of RELEASE-MANIFEST

check_tree() verifies the signature against PUBLIC_KEYS, then every file
against the manifest: a changed, missing, extra or symlinked file fails.
Because the signature covers a list of files and not the zip, it still holds
after the zip is unpacked, however the files got there.

Verify only: nothing here can sign. The signature format is minisign's
(https://jedisct1.github.io/minisign/), so `minisign -Vm RELEASE-MANIFEST
-P <key>` checks the same thing by hand. Standard library only, because
scripts/bootstrap.sh runs this before a venv exists; that script carries a
copy of this file, and test_release_signature.py keeps the two identical.

Command line:
  python3 release_signature.py verify DIR            exit 0 signed, 1 not
  python3 release_signature.py manifest DIR X.Y.Z    prints DIR's manifest
"""
import base64
import binascii
import hashlib
import os
import re
import stat
import sys

# minisign public keys (the second line of a .pub file). A release signed by
# any of them is accepted: the one in use, and a spare kept offline.
PUBLIC_KEYS = (
    "RWQ3uMDLgy8de0xkC/Jw21Rvegf3VbTKSwMS1kJd/pf5rKAnDkOxiomC",
    "RWTdqeKCthbsrWPPOg/B/kIMVH36gNDf5XmhTsEXqxqIQqaDt0uX9isZ",
)

# False: an unsigned release is reported, and still installs. True: refused.
ENFORCE = True

MANIFEST = "RELEASE-MANIFEST"
SIGNATURE = "RELEASE-MANIFEST.minisig"
_HEADER = "Aerodrome release manifest 1"
_MAX_MANIFEST = 4 * 1024 * 1024
_MAX_SIGNATURE = 4096
_LINE = re.compile(r"([0-9a-f]{64})  (.+)")
_VERSION = re.compile(r"Version: ([0-9]+\.[0-9]+\.[0-9]+)")


class SignatureError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


# --- Ed25519 verification (RFC 8032, section 5.1) ---------------------------
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    e = (y1 - x1) * (y2 - x2) % _P
    f = (y1 + x1) * (y2 + x2) % _P
    c = 2 * t1 * t2 * _D % _P
    d = 2 * z1 * z2 % _P
    p, q, r, s = f - e, d - c, d + c, f + e
    return p * q % _P, r * s % _P, q * r % _P, p * s % _P


def _mul(n, a):
    out = (0, 1, 1, 0)
    while n:
        if n & 1:
            out = _add(out, a)
        a = _add(a, a)
        n >>= 1
    return out


def _same(a, b):
    return (a[0] * b[2] - b[0] * a[2]) % _P == 0 and (a[1] * b[2] - b[1] * a[2]) % _P == 0


def _decode(raw):
    """The curve point for 32 bytes, or None when they don't encode one."""
    y = int.from_bytes(raw, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P or (x == 0 and sign):
        return None
    if x & 1 != sign:
        x = _P - x
    return x, y, 1, x * y % _P


_BASE = _decode((4 * pow(5, _P - 2, _P) % _P).to_bytes(32, "little"))


def ed25519_verify(public, message, signature):
    if len(public) != 32 or len(signature) != 64:
        return False
    a, r = _decode(public), _decode(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % _L
    return _same(_mul(s, _BASE), _add(r, _mul(h, a)))


# --- minisign ---------------------------------------------------------------
def _b64(text, size):
    raw = base64.b64decode(text.strip(), validate=True)
    if len(raw) != size:
        raise ValueError("wrong length")
    return raw


def verify_minisign(data, signature_text, public_keys):
    """The key (base64) that signed `data`; SignatureError if none did."""
    try:
        lines = signature_text.splitlines()
        if len(lines) != 4 or not lines[0].startswith("untrusted comment: ") \
                or not lines[2].startswith("trusted comment: "):
            raise ValueError("not a minisign signature")
        sig = _b64(lines[1], 74)
        comment_sig = _b64(lines[3], 64)
        if sig[:2] != b"ED":
            raise ValueError("unsupported signature type")
    except (ValueError, binascii.Error):
        raise SignatureError("bad_signature", "Its signature file can't be read.")
    comment = lines[2][len("trusted comment: "):].encode("utf-8")
    for text in public_keys:
        key = _b64(text, 42)
        if key[2:10] != sig[2:10]:
            continue
        digest = hashlib.blake2b(data, digest_size=64).digest()
        if ed25519_verify(key[10:], digest, sig[10:]) \
                and ed25519_verify(key[10:], sig[10:] + comment, comment_sig):
            return text
        raise SignatureError("bad_signature", "Its signature doesn't match its file list.")
    raise SignatureError("unknown_key", "It was signed with a key Aerodrome doesn't know.")


# --- the manifest -----------------------------------------------------------
def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _files(root, skip=()):
    """(regular files, anything else that isn't a folder), as paths relative
    to root. `skip` names top-level entries to leave out."""
    root = os.fspath(root)
    regular, other = [], []

    def fail(e):
        raise e

    for folder, dirs, names in os.walk(root, onerror=fail):
        rel = os.path.relpath(folder, root)
        prefix = "" if rel == "." else rel.replace(os.sep, "/") + "/"
        if not prefix:
            dirs[:] = [d for d in dirs if d not in skip]
            names = [n for n in names if n not in skip]
        for d in list(dirs):
            if os.path.islink(os.path.join(folder, d)):
                other.append(prefix + d)
        for n in names:
            mode = os.lstat(os.path.join(folder, n)).st_mode
            (regular if stat.S_ISREG(mode) else other).append(prefix + n)
    return sorted(regular), sorted(other)


def build_manifest(root, version):
    regular, other = _files(root, skip=(MANIFEST, SIGNATURE))
    if other:
        raise ValueError(f"not a regular file: {other[0]}")
    lines = [_HEADER, f"Version: {version}"]
    for rel in regular:
        if "\n" in rel or "\r" in rel:
            raise ValueError(f"line break in a file name: {rel!r}")
        lines.append(f"{_sha256(os.path.join(root, rel))}  {rel}")
    return "\n".join(lines) + "\n"


def parse_manifest(data):
    """(version, {path: sha256}) — anything not exactly right is refused."""
    bad = SignatureError("bad_manifest", "Its file list can't be read.")
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        raise bad
    version = _VERSION.fullmatch(lines[1]) if len(lines) > 3 else None
    if lines[0] != _HEADER or not version or lines[-1] != "":
        raise bad
    files = {}
    for line in lines[2:-1]:
        m = _LINE.fullmatch(line)
        if not m or m.group(2) in files:
            raise bad
        files[m.group(2)] = m.group(1)
    return version.group(1), files


def _read(root, name, limit):
    path = os.path.join(root, name)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise SignatureError("bad_signature", f"{name} isn't a regular file.")
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except FileNotFoundError:
        raise SignatureError("unsigned", "It has no signature.")
    if len(data) > limit:
        raise SignatureError("bad_signature", f"{name} is too big.")
    return data


def check_tree(root, skip=(), public_keys=None):
    """{"signed", "code", "message", "files", "key"} for a release tree.

    `skip` names top-level entries that aren't part of this copy of the
    release: neither extra nor missing. Never raises."""
    root = os.fspath(root)
    out = {"signed": False, "code": "ok", "message": "Signed release.", "files": [], "key": None}
    try:
        manifest = _read(root, MANIFEST, _MAX_MANIFEST)
        signature = _read(root, SIGNATURE, _MAX_SIGNATURE).decode("utf-8", "replace")
        key = verify_minisign(manifest, signature,
                              PUBLIC_KEYS if public_keys is None else public_keys)
        version, want = parse_manifest(manifest)      # only once the signature holds
        want = {p: h for p, h in want.items() if p.split("/", 1)[0] not in skip}
        regular, other = _files(root, skip=set(skip) | {MANIFEST, SIGNATURE})
        have = set(regular)
        wrong = {p: "extra" for p in regular + other if p not in want}
        for p, digest in want.items():
            if p not in have:
                wrong[p] = "missing"
            elif _sha256(os.path.join(root, p)) != digest:
                wrong[p] = "changed"
        if wrong:
            out["files"] = [f"{p} ({what})" for p, what in sorted(wrong.items())][:20]
            raise SignatureError("files_differ", (
                "One of its files doesn't" if len(wrong) == 1
                else f"{len(wrong)} of its files don't") + " match the signed list.")
        with open(os.path.join(root, "VERSION"), encoding="utf-8") as f:
            if f.read(64).strip() != version:
                raise SignatureError("wrong_version", "It was signed as another version.")
        out.update(signed=True, key=key)
    except SignatureError as e:
        out.update(code=e.code, message=str(e))
    except (OSError, ValueError) as e:
        out.update(code="unreadable", message=f"Its signature couldn't be checked: {e}")
    return out


def main(argv):
    if len(argv) == 3 and argv[0] == "manifest":
        sys.stdout.write(build_manifest(argv[1], argv[2]))
        return 0
    if len(argv) == 2 and argv[0] == "verify":
        result = check_tree(argv[1])
        print(result["message"])
        for line in result["files"]:
            print(f"  {line}")
        return 0 if result["signed"] else 1
    print("usage: release_signature.py verify DIR | manifest DIR X.Y.Z", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
RELEASE_SIGNATURE_PY
if sig_out="$(python3 -I "$TMPDIR_BOOT/release_signature.py" verify "$src_root" 2>&1)"; then
    log_ok "Signed release"
elif [ "$ALLOW_UNSIGNED" = true ]; then
    log_warn "This isn't a signed Aerodrome release. Installing it anyway (--allow-unsigned):"
    printf '%s\n' "$sig_out" | sed 's/^/    /'
else
    log_err "This isn't a signed Aerodrome release, so it can't be installed:"
    {
        printf '%s\n' "$sig_out" | sed 's/^/    /'
        echo "    Aerodrome wasn't installed. Download the release again from"
        echo "    https://github.com/${REPO}/releases"
        echo "    Versions before 3.4.213 aren't signed, and neither is a zip you built or"
        echo "    changed yourself. To install one of those anyway, add --allow-unsigned."
    } >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# [5/7] Create the install directory + move the release in
# ---------------------------------------------------------------------------
log_step "5/7" "Setting up install directory..."

# Create the prefix only when it didn't exist (step 2 refused anything else
# that was there). A pre-existing empty folder this account can write is
# used as it is — never chowned.
# The prefix itself is created WITHOUT -p: if something created it since
# step 2 checked (another run, another user), mkdir fails and the folder is
# left alone instead of being taken over.
if [ "$PREFIX_PREEXISTED" = false ]; then
    case "$PREFIX" in
        "$HOME"/*)
            mkdir -p -- "$(dirname -- "$PREFIX")"
            if ! mkdir -- "$PREFIX"; then
                log_err "$PREFIX appeared while this ran; the installer won't use a folder it didn't create. Re-run."
                exit 1
            fi ;;
        *)
            log_info "Creating $PREFIX (requires sudo since it's outside your home)..."
            sudo mkdir -p -- "$(dirname -- "$PREFIX")"
            if ! sudo mkdir -- "$PREFIX"; then
                log_err "$PREFIX appeared while this ran; the installer won't take over a folder it didn't create. Re-run."
                exit 1
            fi
            # chown so the user can write release files, config.yaml, etc.
            # without sudo for the rest of this script and for in-app updates.
            # Numeric ids: `id -gn` complains when the primary group has no name.
            sudo chown "$(id -u):$(id -g)" "$PREFIX" ;;
    esac
    INSTALL_CREATED_BY_US=true
fi

# Move contents to PREFIX. dotglob+nullglob so dotfiles (.gitignore,
# .pii-allowlist, .github/) come along and no unmatched pattern is passed
# literally to mv — the reason errors used to be thrown away, which also hid
# real failures (full disk on the /tmp → PREFIX copy, permissions) and let a
# half-moved tree carry on to install.sh.
shopt -s dotglob nullglob
src_entries=("$src_root"/*)
shopt -u dotglob nullglob
EXTRACTED=true
if ! mv -- "${src_entries[@]}" "$PREFIX/"; then
    log_err "Could not move the release files into $PREFIX (see the mv error above;"
    log_err "usually a full disk or a permissions problem)."
    exit 1
fi
if [ -n "$(ls -A "$src_root")" ] || [ ! -f "$PREFIX/VERSION" ] || [ ! -f "$PREFIX/main.py" ] \
        || [ ! -f "$PREFIX/install.sh" ] || [ ! -f "$PREFIX/config.yaml.example" ]; then
    log_err "Extraction into $PREFIX is incomplete — refusing to continue."
    exit 1
fi
log_ok "Extracted to $PREFIX"

# ---------------------------------------------------------------------------
# [6/7] Initial configuration
# ---------------------------------------------------------------------------
log_step "6/7" "Initial configuration..."
echo ""
echo "  We'll set the bare minimum to get Aerodrome talking to your receiver."
echo "  Everything below — and much more (watchlist, notifications, retention,"
echo "  display preferences) — is editable in the web UI later under the gear"
echo "  menu → Configuration. No reinstall required."
echo ""

# Auto-detect timezone for default offering
detected_tz=""
if [ -r /etc/timezone ]; then
    detected_tz="$(cat /etc/timezone | tr -d '[:space:]')"
elif command -v timedatectl >/dev/null 2>&1; then
    detected_tz="$(timedatectl show --property=Timezone --value 2>/dev/null || true)"
fi
[ -z "$detected_tz" ] && detected_tz="UTC"

# v3.1.0: demo-mode prompt. If --demo wasn't already passed on the
# command line, ask whether the user has a real receiver or wants to
# explore Aerodrome with simulated data. Picking demo mode skips the
# receiver IP/port prompts (uses 127.0.0.1:8080 — the synthetic feeder)
# but still prompts for lat/lon since those become the simulated
# receiver's home coordinates.
if [ "$DEMO_MODE_SET" = false ] && [ "$RECV_IP_SET" = false ]; then
    echo ""
    echo "  Real receiver or demo mode?"
    echo ""
    echo "  Aerodrome needs an ADS-B receiver on your network to track real"
    echo "  aircraft — typically readsb, dump1090-fa, tar1090, or PiAware. If"
    echo "  you don't have one yet, you can install in demo mode and explore"
    echo "  Aerodrome with simulated data."
    echo ""
    echo "  In demo mode:"
    echo "    · 50 simulated aircraft visible at a time, with realistic motion"
    echo "    · ~5% in the US military hex range so military detection demos"
    echo "    · Occasional emergency squawks and watchlist hits"
    echo "    · A small starter watchlist so you can see hits trigger"
    echo "    · Stable across restarts (same simulated aircraft each session)"
    echo "    · Switch to a real receiver anytime via Configuration → Demo"
    echo ""
    echo "  [1] I have a receiver  (default — enter receiver details next)"
    echo "  [2] Demo mode          (skip receiver prompts, install synthetic feeder)"
    echo ""
    DEMO_CHOICE=""
    ask_default "Choice" "1" DEMO_CHOICE
    case "$DEMO_CHOICE" in
        2|d|D|demo|DEMO)
            DEMO_MODE=true
            DEMO_MODE_SET=true
            RECV_IP="127.0.0.1"
            RECV_IP_SET=true
            RECV_PORT="8080"
            RECV_PORT_SET=true
            log_info "Demo mode selected — synthetic feeder will be installed."
            ;;
        *)
            : # real install, proceed with normal prompts
            ;;
    esac
    echo ""
fi

# Receiver IP (required)
if [ "$RECV_IP_SET" = false ]; then
    while [ -z "$RECV_IP" ]; do
        ask_default "ADS-B receiver IP address (e.g. 192.168.1.50)" "" RECV_IP  # pii-ok
        if [ -z "$RECV_IP" ]; then
            log_warn "Receiver IP is required for Aerodrome to do anything useful."
        fi
    done
fi

# Receiver port (default 8080)
if [ "$RECV_PORT_SET" = false ]; then
    ask_default "Receiver port" "8080" RECV_PORT
fi

# Lat/lon (optional, with hint)
echo ""
if [ "$DEMO_MODE" = "true" ]; then
    echo "  Latitude/longitude become the simulated receiver's home position."
    echo "  Aircraft will be generated within ~250km of these coords."
    echo "  Defaults to 40N 75W if you skip. Find your coords at https://www.latlong.net/"
else
    echo "  Receiver location enables the Distance column."
    echo "  Find your coords at https://www.latlong.net/"
fi
echo ""

if [ "$LAT_SET" = false ]; then
    ask_default "Latitude  (decimal, optional, blank to skip)" "" LAT
fi
if [ "$LON_SET" = false ]; then
    ask_default "Longitude (decimal, optional, blank to skip)" "" LON
fi

# Distance unit
if [ "$DIST_UNIT_SET" = false ]; then
    while :; do
        ask_default "Distance unit (mi / nmi / km)" "mi" DIST_UNIT
        case "$DIST_UNIT" in
            mi|nmi|km) break ;;
            *) log_warn "Must be one of: mi, nmi, km" ;;
        esac
    done
fi

# Timezone
# v3.0.14: no prompt. The system timezone is auto-detected (line ~530) and
# used silently. Reasoning: the detection sources (/etc/timezone, timedatectl)
# only ever produce valid IANA names by construction, the system tz is
# almost always what the user wants on their own machine, and asking opens
# the door to typos like "CDT" (an abbreviation, not a valid IANA name)
# that produced broken installs pre-v3.0.14. Users who want a different
# timezone can change it in the web UI's Configuration page after install
# without touching the YAML — or pass --timezone at install time for
# scripted overrides. The post-install banner points users to /config so
# they know where to adjust this and other settings.
if [ "$TIMEZONE_SET" = false ]; then
    TIMEZONE="$detected_tz"
    log_info "Time zone: $TIMEZONE (auto-detected; change later in web UI → Configuration)"
fi

# Patch config.yaml from .example with the prompted values, BEFORE install.sh
# runs — install.sh's "if config.yaml doesn't exist, copy from .example" check
# will then see config.yaml exists and won't overwrite our patched copy.
log_info "Writing config.yaml..."
cp "$PREFIX/config.yaml.example" "$PREFIX/config.yaml"

# Use python3 for YAML-safe substitution (we know it's installed by now)
RECV_IP="$RECV_IP" RECV_PORT="$RECV_PORT" LAT="$LAT" LON="$LON" \
DIST_UNIT="$DIST_UNIT" TIMEZONE="$TIMEZONE" DEMO_MODE="$DEMO_MODE" \
python3 - "$PREFIX/config.yaml" <<'PYEOF'
import os, re, sys
path = sys.argv[1]
recv_ip = os.environ["RECV_IP"]
recv_port = os.environ["RECV_PORT"]
lat = os.environ["LAT"].strip()
lon = os.environ["LON"].strip()
dist_unit = os.environ["DIST_UNIT"]
tz = os.environ["TIMEZONE"]
demo_mode = os.environ.get("DEMO_MODE", "false") == "true"

with open(path) as f:
    text = f.read()

def sub_quoted(key_indent_re, value):
    """Replace a `key: "..."` line preserving indent and any trailing comment."""
    nonlocal_text = [text]
    pat = re.compile(rf'^({key_indent_re})"[^"]*"(.*)$', re.M)
    nonlocal_text[0] = pat.sub(rf'\1"{value}"\2', nonlocal_text[0])
    return nonlocal_text[0]

def sub_bare(key_indent_re, value):
    """Replace a `key: <value>` line where the value is not quoted (number/null)."""
    pat = re.compile(rf'^({key_indent_re})\S+(\s.*)?$', re.M)
    return pat.sub(rf'\1{value}\2', text) if False else pat.sub(
        lambda m: f"{m.group(1)}{value}{m.group(2) or ''}", text)

# receiver.ip — quoted string
text = re.sub(r'^(\s*ip:\s*)"[^"]*"(.*)$', rf'\1"{recv_ip}"\2', text, count=1, flags=re.M)
# receiver.port — bare integer (only first occurrence, which is receiver.port)
text = re.sub(r'^(\s*port:\s*)\S+(\s.*)?$',
              lambda m: f'{m.group(1)}{recv_port}{m.group(2) or ""}',
              text, count=1, flags=re.M)
# receiver.latitude / longitude — bare value (null or number)
lat_val = lat if lat else "null"
lon_val = lon if lon else "null"
text = re.sub(r'^(\s*latitude:\s*)\S+(\s.*)?$',
              lambda m: f'{m.group(1)}{lat_val}{m.group(2) or ""}',
              text, count=1, flags=re.M)
text = re.sub(r'^(\s*longitude:\s*)\S+(\s.*)?$',
              lambda m: f'{m.group(1)}{lon_val}{m.group(2) or ""}',
              text, count=1, flags=re.M)
# receiver.distance_unit — quoted string
text = re.sub(r'^(\s*distance_unit:\s*)"[^"]*"(.*)$',
              rf'\1"{dist_unit}"\2', text, count=1, flags=re.M)
# stats.timezone — quoted string (may be empty)
text = re.sub(r'^(\s*timezone:\s*)"[^"]*"(.*)$',
              rf'\1"{tz}"\2', text, count=1, flags=re.M)

# v3.1.0: demo.enabled — flip to true if --demo. The demo: section
# in config.yaml.example sits at the file's end with `enabled: false`
# directly under the `demo:` header. We find the section first, then
# patch its enabled line — pattern is narrow enough that it won't
# accidentally match other `enabled:` keys elsewhere in the file.
if demo_mode:
    demo_section = re.search(r"^demo:\s*\n", text, re.M)
    if demo_section:
        # Find the next `enabled:` line after the demo header
        after = text[demo_section.end():]
        m = re.search(r"^(\s*enabled:\s*)false(.*)$", after, re.M)
        if m:
            new_after = after[:m.start()] + m.group(1) + "true" + m.group(2) + after[m.end():]
            text = text[:demo_section.end()] + new_after

with open(path, "w") as f:
    f.write(text)
PYEOF
log_ok "config.yaml written"

# ---------------------------------------------------------------------------
# [7/7] Hand off to install.sh
# ---------------------------------------------------------------------------
log_step "7/7" "Running install.sh..."
echo ""
chmod +x "$PREFIX/install.sh"

# v3.1.0: pass demo flags to install.sh when in demo mode. The home
# coords mirror what the bootstrap wrote into config.yaml so the
# feeder service + the seed_watchlist script agree on geometry.
INSTALL_ARGS=()
if [ "$DEMO_MODE" = "true" ]; then
    INSTALL_ARGS+=("--demo")
    INSTALL_ARGS+=("--home-lat" "${LAT:-40.0}")
    INSTALL_ARGS+=("--home-lon" "${LON:--75.0}")
fi
INSTALL_SH_STARTED=true
( cd "$PREFIX" && ./install.sh "${INSTALL_ARGS[@]}" )

# ---------------------------------------------------------------------------
# Optional: open the web UI port in firewalld
# ---------------------------------------------------------------------------
# Several distros (Fedora, openSUSE Tumbleweed, RHEL family) enable
# firewalld by default with a restrictive "public" zone. Port 8000 is
# closed there, which makes the web UI reachable from localhost only —
# not what a user wants in the typical "view the dashboard from my
# laptop" scenario. Offer to open it persistently. Skip silently on
# systems without firewalld (Debian/Ubuntu/Arch in their default state).
if command -v firewall-cmd >/dev/null 2>&1 && \
        systemctl is-active firewalld --quiet 2>/dev/null; then
    # Only offer if port 8000 isn't already open on the default zone.
    # (Capture, then match: no early-exit reader on the right of a pipe.)
    _open_ports="$(sudo firewall-cmd --list-ports 2>/dev/null || true)"
    if [[ " $_open_ports " != *" 8000/tcp "* ]]; then
        echo ""
        log_info "firewalld is active. Port 8000 (the web UI) is currently closed."
        do_open=false
        if [ "$ASSUME_YES" = true ] || [ "$FORCE" = true ]; then
            do_open=true
            log_info "Opening port 8000 automatically (per --yes/--force)"
        else
            read -r -p "  Open port 8000 in firewalld so you can reach the dashboard? [Y/n] " reply || reply=""
            if [[ ! "$reply" =~ ^[Nn]$ ]]; then
                do_open=true
            fi
        fi
        if [ "$do_open" = true ]; then
            if sudo firewall-cmd --add-port=8000/tcp --permanent >/dev/null 2>&1 \
                    && sudo firewall-cmd --reload >/dev/null 2>&1; then
                log_ok "Opened port 8000/tcp permanently on the public zone"
                # Recorded so `uninstall.sh --purge` closes it again — and
                # only then: a port Aerodrome didn't open is never closed by it.
                printf '8000/tcp\n' > "$PREFIX/.aerodrome-firewalld-port" \
                    || log_warn "Could not record that the port was opened (uninstall.sh will print the close command instead)."
            else
                log_warn "Could not open port 8000 — run manually:"
                echo "    sudo firewall-cmd --add-port=8000/tcp --permanent && sudo firewall-cmd --reload"
            fi
        else
            log_info "Port 8000 left closed. To open later:"
            echo "    sudo firewall-cmd --add-port=8000/tcp --permanent && sudo firewall-cmd --reload"
        fi
    fi
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------
COMPLETED=true
# v3.2.1: cross-distro server IP detection — see install.sh for rationale.
# Each probe may fail (no `ip`, inetutils `hostname` without -I): `|| true`
# so pipefail + set -e can't end a finished install before this banner.
SERVER_IP="$(ip -4 route get 1.1.1.1 2>/dev/null \
    | awk '!f && /src/ {for(i=1;i<=NF;i++) if($i=="src" && !f){print $(i+1); f=1}}' || true)"
[ -z "$SERVER_IP" ] && SERVER_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
[ -z "$SERVER_IP" ] && SERVER_IP="$(hostname -i 2>/dev/null | awk '{print $1}' || true)"
[ -z "$SERVER_IP" ] && SERVER_IP="localhost"
echo ""
echo -e "${GREEN}══════════════════════════════════════════════${RESET}"
echo -e "${GREEN}  Bootstrap complete!${RESET}"
echo -e "${GREEN}══════════════════════════════════════════════${RESET}"
echo ""
echo -e "  Aerodrome is running at: ${CYAN}http://${SERVER_IP}:8000${RESET}"
echo ""
if [ "$DEMO_MODE" = "true" ]; then
    echo -e "  ${YELLOW}Demo mode is on.${RESET}"
    echo "  · You'll see a yellow 'Demo mode' banner across every page."
    echo "  · 50 simulated aircraft are visible, with a starter watchlist."
    echo "  · Notifications (if configured) are prefixed with [DEMO]."
    echo ""
    echo -e "  ${YELLOW}When you're ready for a real receiver:${RESET}"
    echo -e "  visit ${CYAN}gear menu → Configuration → Demo${RESET} and use the"
    echo "  'Switch to real receiver' wizard. It will stop the synthetic feeder,"
    echo "  clear demo data, and set up Aerodrome to poll your real receiver."
    echo ""
else
    echo -e "  ${YELLOW}Next step:${RESET} open the URL above, then visit"
    echo -e "  ${CYAN}gear menu → Configuration${RESET} to review and adjust settings"
    echo "  (timezone, watchlist, notifications, retention, display preferences,"
    echo "  and more). The install picked sensible defaults but most users will"
    echo "  want to customize at least a few of them."
    echo ""
fi
echo "  Service:  sudo systemctl status aerodrome"
echo "  Logs:     sudo journalctl -u aerodrome -f"
echo "  Config:   $PREFIX/config.yaml"
echo ""
}

# Nothing above this line has done anything yet: a truncated download stops
# here (or earlier, mid-definition) without running main. The call is a
# { …; } group, so a download cut inside this last line can't parse, and
# runs nothing — not even main with the flags dropped.
[ "${AERODROME_BOOTSTRAP_SOURCE_ONLY:-0}" = 1 ] || { main "$@"; }
