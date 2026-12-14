#!/usr/bin/env bash
set -euo pipefail
browser_dir="${BROWSER_DIR:-/usr/local/115Browser}"
cd "$browser_dir"

# Root-mode Chromium still requires --no-sandbox. Chromium 125's --test-type
# skips startup infobars, including the unsupported-command-line warning.
extra_args=()
if [[ "${ENABLE_COOKIE_EXTENSION:-false}" == "true" ]]; then
  extra_args+=("--load-extension=${RUNTIME_DIR:-/run/115}/115Cookie")
fi
# The download API drives the logged-in browser through this port. Chromium binds
# it to 127.0.0.1 inside the container and Compose never publishes it.
if [[ "${ENABLE_DOWNLOAD_API:-true}" == "true" ]]; then
  extra_args+=("--remote-debugging-port=${BROWSER_DEBUG_PORT:-9222}")
fi

# 115's download engine rewrites <file>.115chrome_<id>_0.cfg (~8 KB) every ~2 MB
# and calls fdatasync() each time, stalling multi-file batches on Btrfs/HDD RAID
# for minutes while Chrome_CfgHandl drains thousands of queued barrier flushes.
# Preloading libeatmydata turns fsync/fdatasync in 115Browser into page-cache
# writes without affecting the Python download API or session state persistence.
eatmydata_lib="${EATMYDATA_LIB:-/usr/lib/x86_64-linux-gnu/libeatmydata.so}"
if [[ "${ASYNC_DOWNLOAD_SYNC:-true}" == "true" && -f "$eatmydata_lib" && ":${LD_PRELOAD:-}:" != *":$eatmydata_lib:"* ]]; then
  export LD_PRELOAD="${eatmydata_lib}${LD_PRELOAD:+:$LD_PRELOAD}"
fi

# 115 keeps its login (CID, SEID, UID, KID) in session cookies. Chromium writes
# them to the profile but deletes them at startup unless the last session is
# restored, so without this flag closing the browser or restarting the container
# logs 115 out. It also reopens the previous tabs.
# 115's download engine sometimes runs a callback for a request it has already
# freed after a network error. Chromium 125 then stops the whole browser with
# "Detected dangling raw_ptr in unretained": the check defaults to crashing, and
# only Chrome itself turns it into a report through Google's field trials, which
# a Chromium fork never receives. Downloads would otherwise kill the browser.
# Do not ignore TLS certificate errors or disable Chromium site isolation.
exec "$browser_dir/115Browser" \
  "--user-data-dir=${PROFILE_DIR_IN_CONTAINER:-/etc/115}" \
  --no-sandbox \
  --test-type \
  --no-first-run \
  --no-default-browser-check \
  --start-maximized \
  --restore-last-session \
  --disable-features=PartitionAllocUnretainedDanglingPtr \
  --lang=zh-CN \
  "${extra_args[@]}" "$@"
