#!/bin/sh
# Launcher for talkback's hooks and /talkback command: runs talkback.py with uv, or with a system Python if uv
# isn't there yet, and starts the uv install in the background when neither exists. Never blocks, never uses sudo.
# A hook always exits 0: Claude Code takes exit code 2 from a hook as "block this prompt" (or "don't stop yet"), and
# 2 is also what uv and python exit with when they can't find an interpreter or the script.
here=${0%/*}
py="$here/talkback.py"
state="${TALKBACK_HOME:-$HOME/.talkback}"
# A Python version picked for the user's own project must not pick talkback's: the engine pins the one it needs.
unset UV_PYTHON

# /talkback's words arrive on stdin. Save them before anything else reads stdin, and pass a path
# so the shell never word-splits, expands, or redirects them.
if [ "$1" = "--from-stdin" ]; then
  shift
  args_file=$(mktemp "${TMPDIR:-/tmp}/talkback-args.XXXXXX") || exit 1
  cat > "$args_file" || { rm -f "$args_file"; exit 1; }
  # Git Bash: uv.exe gets this path only through MSYS conversion, which MSYS_NO_PATHCONV=1 turns off.
  if command -v cygpath >/dev/null 2>&1; then
    args_file=$(cygpath -m "$args_file" 2>/dev/null || printf '%s' "$args_file")
  fi
  set -- --args-file "$args_file" "$@"
fi

# True when the marker file (uv-failed, python-failed) is younger than an hour (ensure_uv uses the same wait).
failed_recently() {
  [ -f "$1" ] || return 1
  now=$(date +%s)
  if mtime=$(stat -c %Y "$1" 2>/dev/null); then
    :
  else
    mtime=$(stat -f %m "$1" 2>/dev/null) || return 1
  fi
  [ $((now - mtime)) -lt 3600 ]
}

# Run this script again in the background with the given words, holding the lock file $1 (the hook returns at once).
# It is the lock talkback.py's FileLock takes, so a shell starter and ensure_uv can't overlap.
in_background() {
  lock=$1
  shift
  (
    if command -v flock >/dev/null 2>&1; then
      exec flock "$lock" /bin/sh "$0" "$@"
    elif command -v perl >/dev/null 2>&1; then
      # Clear FD_CLOEXEC or perl drops the lock on exec (Perl sets it by default).
      exec perl -e 'use Fcntl qw(:flock F_SETFD); open my $fh, ">>", shift or die $!; flock($fh, LOCK_EX) or die $!; fcntl($fh, F_SETFD, 0) or die $!; exec @ARGV or die $!' \
        "$lock" /bin/sh "$0" "$@"
    else
      exec /bin/sh "$0" "$@"
    fi
  ) </dev/null >/dev/null 2>&1 &
}

has_python() {
  "$1" python find --no-config --no-project --no-python-downloads >/dev/null 2>&1
}

# Background only: let uv ($1) fetch a Python if the machine has none, then start the voice's first-run setup.
# 3.12 is the version the engine uses, so nothing is downloaded twice.
finish_setup() {
  cd "$state" || return
  if ! has_python "$1"; then
    failed_recently "$state/python-failed" && return
    if ! UV_PYTHON_INSTALL_BIN=0 "$1" python install --no-config 3.12 >"$state/python-install.log" 2>&1; then
      : >"$state/python-failed"
      return
    fi
    rm -f "$state/python-failed"
  fi
  [ -f "$state/installed" ] || "$1" run --no-config --no-project --quiet python "$py" _warm
}

# Internal, only from the locked background starter below. Same markers as ensure_uv:
# uv-starting.json while it runs, uv-failed if no binary appears. The caller holds uv.lock.
if [ "$1" = "_uv_install" ]; then
  trap 'rm -f "$state/uv-starting.json"' EXIT
  if [ -x "$state/uv/uv" ] || [ -x "$state/uv/uv.exe" ]; then
    rm -f "$state/uv-failed"
    exit 0
  fi
  if failed_recently "$state/uv-failed"; then
    exit 0
  fi
  mkdir -p "$state"
  printf '{"since":%s}\n' "$(date +%s)" >"$state/uv-starting.json"
  curl -LsSf https://astral.sh/uv/install.sh | UV_UNMANAGED_INSTALL="$state/uv" UV_NO_MODIFY_PATH=1 sh >"$state/uv-install.log" 2>&1
  rm -f "$state/uv-starting.json"
  for c in "$state/uv/uv" "$state/uv/uv.exe"; do
    if [ -x "$c" ]; then
      rm -f "$state/uv-failed"
      finish_setup "$c"
      exit 0
    fi
  done
  : >"$state/uv-failed"
  exit 0
fi

uv=$(command -v uv 2>/dev/null)
if [ -z "$uv" ]; then
  for c in "$state/uv/uv" "$state/uv/uv.exe" "$HOME/.local/bin/uv" "$HOME/.local/bin/uv.exe" \
           /opt/homebrew/bin/uv /usr/local/bin/uv "$HOME/.cargo/bin/uv"; do
    if [ -x "$c" ]; then uv=$c; break; fi
  done
fi
if [ "$1" = "_finish_setup" ]; then
  [ -n "$uv" ] && finish_setup "$uv"
  exit 0
fi
if [ -n "$uv" ]; then
  if [ "$1" = "hook" ]; then
    # Without a Python on the machine, uv would download one here, while the user's prompt waits; and the hook's
    # timeout would kill the download, so the next prompt would wait for it again. Fetch it in the background.
    if ! "$uv" run --no-config --no-project --no-python-downloads --quiet python "$py" "$@" && ! has_python "$uv"; then
      mkdir -p "$state"
      failed_recently "$state/python-failed" || in_background "$state/python.lock" _finish_setup
    fi
    exit 0
  fi
  exec "$uv" run --no-config --no-project --quiet python "$py" "$@"
fi

# No uv yet: talkback.py is standard-library only, so any Python 3.8+ can run it (it installs uv itself).
# A Mac without the Command Line Tools has a python3 stub that opens Apple's install dialog: skip Python there.
no_python=
if [ "$(uname -s 2>/dev/null)" = Darwin ] && ! xcode-select -p >/dev/null 2>&1; then
  no_python=1
fi
for p in python3 python; do
  [ -n "$no_python" ] && break
  if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
    if [ "$1" = "hook" ]; then
      "$p" "$py" "$@"
      exit 0
    fi
    exec "$p" "$py" "$@"
  fi
done

# Neither: one session-start fetches uv in the background (Astral's installer, no PATH or profile changes).
if [ "$1" = "hook" ] && [ "$2" = "session-start" ]; then
  mkdir -p "$state"
  if failed_recently "$state/uv-failed"; then
    exit 0
  fi
  if ! command -v curl >/dev/null 2>&1; then
    printf '%s\n' "talkback: curl not found, so uv can't be downloaded." >"$state/uv-install.log"
    : >"$state/uv-failed"
    exit 0
  fi
  in_background "$state/uv.lock" _uv_install
  exit 0
fi
[ "$1" = "hook" ] && exit 0
# Nothing will read the saved words. Remove them before telling the user to retry.
if [ "$1" = "--args-file" ] && [ -n "$2" ]; then
  rm -f "$2"
fi
if [ -f "$state/uv-failed" ]; then
  echo "talkback needs uv: the automatic install failed (see $state/uv-install.log). Install it yourself: https://docs.astral.sh/uv/getting-started/installation/"
else
  echo "talkback is installing uv in the background; try again in a minute. If that doesn't help, install uv: https://docs.astral.sh/uv/getting-started/installation/"
fi
