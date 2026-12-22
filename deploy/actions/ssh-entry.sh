#!/bin/sh
# Root-owned forced command. Never interpret the SSH command or forward stdin.
set -eu
printf '%s' "${SSH_ORIGINAL_COMMAND-}" | /usr/bin/sudo -n -u blog-app -- /usr/local/libexec/speaive-deploy
