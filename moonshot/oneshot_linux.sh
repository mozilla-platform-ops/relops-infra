#!/usr/bin/env bash

set -euo pipefail
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
# set -x
trap 'echo "Error at line $LINENO. Aborting."; exit 1' ERR

# oneshot script:
#   reimages and converges a linux moonshot hardware host

# user settings
RONIN_PUPPET_REPO_PATH="$HOME/git/ronin_puppet"


########
######## non-user editable section below ########
########


# functions

countdown() {
    local remaining="$1"
    local label="${2:-}"
    local interval

    while (( remaining > 0 )); do
        if [[ -n "$label" ]]; then
            printf '%s: %dm %02ds remaining\n' "$label" "$((remaining / 60))" "$((remaining % 60))"
        fi
        interval=$((remaining < 30 ? remaining : 30))
        sleep "$interval"
        remaining=$((remaining - interval))
    done
}

# Use a wall-clock timeout even if DNS, a proxy, or a remote command stalls.
run_probe() {
    local remaining=$(( $1 - SECONDS ))
    shift
    (( remaining > 0 )) || return 124
    if (( remaining > 5 )); then
        remaining=5
    fi
    python3 -c '
import subprocess
import sys

try:
    result = subprocess.run(sys.argv[2:], timeout=int(sys.argv[1]))
except subprocess.TimeoutExpired:
    sys.exit(124)
sys.exit(result.returncode)
' "$remaining" "$@"
}

write_preimage_sentinel() {
    local deadline=$(( SECONDS + 10 ))
    local login path
    for login in "$HOSTNAME" "${SSH_USER}@${HOSTNAME}"; do
        if path=$(run_probe "$deadline" ssh "${SSH_PROBE_OPTIONS[@]}" \
            -o StrictHostKeyChecking=yes "$login" \
            'mktemp /var/tmp/moonshot-reimage.XXXXXXXXXXXX' 2>/dev/null) &&
            [[ "$path" =~ ^/var/tmp/moonshot-reimage\.[[:alnum:]]{12}$ ]]; then
            SENTINEL_PATH="$path"
            SENTINEL_LOGIN="$login"
            echo "Wrote pre-image sentinel on ${HOSTNAME}."
            printf 'Pre-image sentinel path: %s\n' "$SENTINEL_PATH"
            return
        fi
    done
    echo "Warning: could not write a pre-image sentinel on ${HOSTNAME}; continuing with imaging." >&2
}

wait_for_readiness_retry() {
    local remaining=$(( SSH_DEADLINE - SECONDS ))
    (( remaining > 0 )) || return 1
    local delay=$(( remaining < 30 ? remaining : 30 ))
    echo "$1 for ${HOSTNAME} failed, retrying in ${delay} seconds..."
    countdown "$delay"
}

run_remote_script() {
  local host="$1"
  local script="$2"
  if [[ -z "$host" || -z "$script" ]]; then
    echo "Usage: run_remote_script <host> <script.sh>"
    return 1
  fi

  # Create remote temp path (no pipeline; no subshell)
  local remote_tmp
  remote_tmp=$(ssh "$host" 'mktemp /tmp/remote_script.XXXXXX.sh') || return $?
  echo "Uploading and running on $host:$remote_tmp"

  # Stream the local script into the remote file, then run it
  # Read the local script in this shell to keep /dev/fd/* valid.
  ssh "$host" "cat > '$remote_tmp' && chmod +x '$remote_tmp' && bash '$remote_tmp'" < "$script" || return $?

  echo "Remote script kept at: $host:$remote_tmp"
}

run_bootstrap() {
  if [[ -n "${ONESHOT_PUPPET_REPO:-}" && -n "${ONESHOT_PUPPET_BRANCH:-}" ]]; then
    run_remote_script "${SSH_USER}@${HOSTNAME}" <(echo "$REMOTE_SCRIPT")
  else
    ssh "${SSH_USER}@${HOSTNAME}" sudo bash -c "/tmp/bootstrap.sh"
  fi
}

finish_bootstrap() {
  local bootstrap_log bootstrap_status tee_status
  local -a pipeline_status
  bootstrap_log=$(mktemp "${TMPDIR:-/tmp}/moonshot-bootstrap.XXXXXX") || return $?
  echo "Bootstrap output log: $bootstrap_log"
  # Capture both statuses immediately; SSH commonly returns 255 during reboot.
  if run_bootstrap 2>&1 | tee "$bootstrap_log"; then
    pipeline_status=("${PIPESTATUS[@]}")
  else
    pipeline_status=("${PIPESTATUS[@]}")
  fi
  bootstrap_status=${pipeline_status[0]}
  tee_status=${pipeline_status[1]}
  if (( tee_status != 0 )); then
    echo "Could not capture bootstrap output; log: $bootstrap_log" >&2
    return "$tee_status"
  fi
  if (( bootstrap_status == 255 )) && grep -Eq '^Success\. Rebooting\.\.\.[[:space:]]*$' "$bootstrap_log"; then
    echo "Bootstrap reported success; SSH disconnected during the requested reboot."
  elif (( bootstrap_status != 0 )); then
    echo "Bootstrap exited with status $bootstrap_status; convergence success is unconfirmed." >&2
    echo "Check the host and bootstrap output before retrying: $bootstrap_log" >&2
    return "$bootstrap_status"
  fi

  if [[ "$PYFIGLET_PRESENT" == true ]]; then
    pyfiglet -f smslant "$HOST_NUMBER complete" || true
  fi
  printf '\n=== SUCCESS: %s bootstrap complete ===\n' "$HOSTNAME"
  echo "The host may still be rebooting. Bootstrap output: $bootstrap_log"
}


# main

# args
if [[ $# -lt 5 || $# -gt 7 ]]; then
  echo "Usage: $0 <chassis> <cartridge> <host_number> <role> <os_version> [--ronin-settings <path>]" >&2
  echo "Set SKIP_REIMAGE=1 to skip reimaging and only converge the host." >&2
  echo "Set SKIP_CONVERGE=1 to stop after imaging and SSH checks." >&2
  exit 1
fi
CHASSIS="$1"
CARTRIDGE="$2"
HOST_NUMBER="$3"
ROLE="$4"
OS_VERSION="$5"
RONIN_SETTINGS_PATH=""
if [[ $# -gt 5 ]]; then
  if [[ $# -ne 7 || "$6" != "--ronin-settings" || -z "$7" ]]; then
    echo "Usage: $0 <chassis> <cartridge> <host_number> <role> <os_version> [--ronin-settings <path>]" >&2
    echo "Set SKIP_REIMAGE=1 to skip reimaging and only converge the host." >&2
    echo "Set SKIP_CONVERGE=1 to stop after imaging and SSH checks." >&2
    exit 1
  fi
  if [[ ! -f "$7" || ! -r "$7" ]]; then
    echo "Error: ronin_settings file is not readable: $7" >&2
    exit 1
  fi
  RONIN_SETTINGS_PATH="$(cd "$(dirname "$7")" && pwd -P)/$(basename "$7")"
fi

# 18.04 uses root, newer versions use relops
if [[ "$OS_VERSION" == "1804" ]]; then
  SSH_USER="root"
else
  SSH_USER="relops"
fi

# TODO: show usage if any args are missing
if [[ -z "$CHASSIS" || -z "$CARTRIDGE" || -z "$HOST_NUMBER" || -z "$ROLE" || -z "$OS_VERSION" ]]; then
  echo "Usage: $0 <chassis> <cartridge> <host_number> <role> <os_version> [--ronin-settings <path>]"
  echo "Set SKIP_REIMAGE=1 to skip reimaging and only converge the host."
  echo "Set SKIP_CONVERGE=1 to stop after imaging and SSH checks."
  echo "Example: $0 1 3 023 gecko_t_linux_2404_talos 2404"
  exit 1
fi

if [[ ! "$HOST_NUMBER" =~ ^[0-9]+$ ]]; then
  echo "Error: host_number must be the numeric worker ID (for example, 046), not a hostname or FQDN." >&2
  exit 1
fi

if [[ ! "$CHASSIS" =~ ^[0-9]+$ ]]; then
  echo "Error: chassis must be numeric." >&2
  exit 1
fi

if [[ "$OS_VERSION" != "1804" && "$OS_VERSION" != "2404" ]]; then
  echo "Error: expected OS version 1804 or 2404, got: $OS_VERSION" >&2
  exit 1
fi

# Require the Relops common RSA key before any imaging work. Match the
# fingerprint, since agent comments and local key filenames can vary.
if [[ -z "${SKIP_REIMAGE:-}" ]]; then
  ILO_KEY_FINGERPRINT='SHA256:iPO+iaKxEP9QOyIm3zC8/os20+GHLerfndIFRlgh5FQ'
  if ! AGENT_KEYS=$(ssh-add -l 2>&1); then
    printf 'Error: could not list SSH-agent identities: %s\n' "$AGENT_KEYS" >&2
    echo 'Start or connect to ssh-agent, then run: ssh-add ~/.ssh/id_rsa_relops_2020-05-07' >&2
    exit 1
  fi
  if ! awk -v fingerprint="$ILO_KEY_FINGERPRINT" '$2 == fingerprint { found=1 } END { exit !found }' <<< "$AGENT_KEYS"; then
    echo 'Error: the HP iLO SSH key (Relops common RSA key) is not loaded in ssh-agent.' >&2
    echo "Expected fingerprint: $ILO_KEY_FINGERPRINT" >&2
    echo 'Run: ssh-add ~/.ssh/id_rsa_relops_2020-05-07' >&2
    echo 'Find the key under "Relops Common Keys 2020-05-07" in Relops 1Password.' >&2
    exit 1
  fi
fi

# calculated
if (( CHASSIS > 7 )); then
  DATACENTER="mdc2"
else
  DATACENTER="mdc1"
fi
HOSTNAME="t-linux64-ms-${HOST_NUMBER}.test.releng.${DATACENTER}.mozilla.com"

# get the calling script's info for ascii art display
#
# 1. Get the Parent Process ID
CALLER_PID=$PPID
# 2. Get the full command line of the parent process.
#    -o command= : Specifies the output format to be the 'command' field.
#    The equals sign (=) suppresses the header line.
CALLER_FULL_CMD=$(ps -o command= -p $CALLER_PID)
# echo "** $CALLER_FULL_CMD **"
CALLING_SCRIPT_NAME=$(basename "$CALLER_FULL_CMD" | cut -d' ' -f1)
# TODO: check that caller had 'oneshot' in the name?
# echo "** Called from script: $CALLING_SCRIPT_NAME **"
CALLING_SNIPPET=$(echo "$CALLING_SCRIPT_NAME" | cut -f1 -d '.' | sed -e 's/^oneshot_//' -e 's/_/ /g')
# echo "** Calling snippet: $CALLING_SNIPPET **"
CALLING_SNIPPED_CAPITALIZED=$(echo "$CALLING_SNIPPET" | awk '{for(i=1;i<=NF;i++) $i=toupper(substr($i,1,1)) substr($i,2)}1')

# check if pyfiglet is available for ascii art
if uv tool run pyfiglet a >/dev/null 2>&1; then
    PYFIGLET_PRESENT=true
    pyfiglet() { uv tool run pyfiglet "$@"; }
elif command -v pyfiglet >/dev/null 2>&1; then
    PYFIGLET_PRESENT=true
else
    PYFIGLET_PRESENT=false
    echo "pyfiglet command not found, minimal-ascii-art mode enabled. :("
fi

# ensure that flock is available
if ! command -v flock >/dev/null 2>&1; then
  echo "flock command not found, please install it to proceed."
  echo "  on os x, install with 'brew install flock'"
  exit 1
fi

# heredoc for ascii art (fonts are default (nothing specified) and 'slant')
cat << "EOF"
  ___                  _           _   _
 / _ \ _ __   ___  ___| |__   ___ | |_| |
| | | | '_ \ / _ \/ __| '_ \ / _ \| __| |
| |_| | | | |  __/\__ \ | | | (_) | |_|_|
 \___/|_| |_|\___||___/_| |_|\___/ \__(_)

EOF

if [[ "$PYFIGLET_PRESENT" == true ]]; then
  pyfiglet -f slant "$CALLING_SNIPPED_CAPITALIZED" | sed 's/^/        /'
else
  echo ""
  echo "         ** $CALLING_SNIPPED_CAPITALIZED **"
  echo ""
fi

# Source the selected settings file so its bootstrap variables apply locally too.
if [[ -n "$RONIN_SETTINGS_PATH" && -z "${SKIP_CONVERGE:-}" ]]; then
  echo "Sourcing ronin_settings file: $RONIN_SETTINGS_PATH"
  # shellcheck source=/dev/null
  source "$RONIN_SETTINGS_PATH"
fi

# show all of the options we are using
echo "CHASSIS:                        $CHASSIS"
echo "CARTRIDGE:                      $CARTRIDGE"
echo "HOST_NUMBER:                    $HOST_NUMBER"
echo "HOSTNAME (uses HOST_NUMBER):    $HOSTNAME"
echo "ROLE:                           $ROLE"
echo "ONESHOT_PUPPET_REPO:            ${ONESHOT_PUPPET_REPO:-}"
echo "ONESHOT_PUPPET_BRANCH:          ${ONESHOT_PUPPET_BRANCH:-}"
echo "RONIN_SETTINGS_PATH:            ${RONIN_SETTINGS_PATH:-<none>}"
echo ""

# if skip_reimage is set, inform user
if [[ -n "${SKIP_REIMAGE:-}" ]]; then
  echo "NOTE: SKIP_REIMAGE is set; the reimage step will be skipped."
  echo ""
fi

if [[ -n "${SKIP_CONVERGE:-}" ]]; then
  echo "NOTE: SKIP_CONVERGE is set; delivery and Puppet bootstrap will be skipped."
  echo ""
fi

#
if [[ -n "$RONIN_SETTINGS_PATH" ]]; then
  if [[ -n "${SKIP_CONVERGE:-}" ]]; then
    echo "NOTE: The selected ronin_settings file will not be sent while SKIP_CONVERGE is set."
  else
    echo "NOTE: The selected ronin_settings file will be sent to the host."
  fi
  echo ""
fi

# confirm with user before proceeding
if [[ -z "${SKIP_REIMAGE:-}" ]]; then
  echo "Drain workers and let Taskcluster tasks finish. Reimaging forces power off." >&2
fi
read -p "Proceed? (y/N) " -n 1 -r || true
echo ""  # move to a new line
if [[ ! "${REPLY:-}" =~ ^[Yy]$ ]] ; then
    echo "Aborting per user request."
    exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required for bounded SSH readiness checks." >&2
  exit 1
fi
SSH_PROBE_OPTIONS=(-n -T -o BatchMode=yes -o ConnectTimeout=5 -o ControlPath=none)
SENTINEL_PATH=""
SENTINEL_LOGIN=""
VERIFY_REPLACEMENT_KEY=true
if [[ -n "${SKIP_REIMAGE:-}" ]]; then
  echo "SKIP_REIMAGE is set; skipping reimage step."
  VERIFY_REPLACEMENT_KEY=false
  if [[ "${ONESHOT_POST_REIMAGE:-}" == "1" ]]; then
    VERIFY_REPLACEMENT_KEY=true
    SENTINEL_PATH="${ONESHOT_PREIMAGE_SENTINEL:-}"
    if [[ -n "$SENTINEL_PATH" && ! "$SENTINEL_PATH" =~ ^/var/tmp/moonshot-reimage\.[[:alnum:]]{12}$ ]]; then
      echo "Error: invalid saved pre-image sentinel path." >&2
      exit 1
    fi
    SENTINEL_LOGIN="$HOSTNAME"
    echo "Checking the replacement SSH host key after the recorded reimage."
  fi
else
  write_preimage_sentinel
  # Use flock to serialize reimage operations per chassis
  LOCK_FILE="/tmp/moonshot_chassis_${CHASSIS}.lock"
  
  echo "Acquiring lock for chassis ${CHASSIS}..."
  (
    flock -x 200
    echo "Lock acquired for chassis ${CHASSIS}."
    
    set -x
    # reimage the host
    echo "Reimaging chassis ${CHASSIS} cartridge ${CARTRIDGE}..."
    "$SCRIPT_DIR/reimage_${OS_VERSION}.sh" "${CHASSIS}" "${CARTRIDGE}"
    echo ""
    echo "Reimaging started."
    set +x
    
    echo "Lock released for chassis ${CHASSIS}."
  ) 200>"$LOCK_FILE"

  # sleep to allow the host to finish installation
  # 18.04 takes longer, so sleep 18 minutes; otherwise 14 minutes
  if [[ "$OS_VERSION" == "1804" ]]; then
    echo "Sleeping 18 minutes to allow host to finish OS installation (18.04 takes longer)..."
    countdown 1080 "OS install wait"
  else
    echo "Sleeping 14 minutes to allow host to finish OS installation..."
    countdown 840 "OS install wait"
  fi
  echo "Sleep complete."
fi

# Allow TCP and authenticated SSH to share one ten-minute deadline.
SSH_DEADLINE=$(( SECONDS + 600 ))
echo "Checking SSH connectivity to host..."
while ! run_probe "$SSH_DEADLINE" nc -vz "$HOSTNAME" 22 >/dev/null 2>&1; do
  if ! wait_for_readiness_retry "SSH port check"; then
    echo "Error: timed out waiting for port 22 on ${HOSTNAME}." >&2
    exit 1
  fi
done
echo "SSH connectivity to ${HOSTNAME} verified."

EXPECTED_OS="ubuntu ${OS_VERSION:0:2}.${OS_VERSION:2:2}"
# shellcheck disable=SC2016 # Expand the OS fields in the remote shell.
REMOTE_PROBE='if [ -r /etc/os-release ]; then . /etc/os-release; fi; printf "MOONSHOT_OS=%s %s\n" "${ID:-unknown}" "${VERSION_ID:-unknown}"'
if [[ -n "$SENTINEL_PATH" ]]; then
  REMOTE_PROBE+="; if test -f '$SENTINEL_PATH'; then echo MOONSHOT_SENTINEL=present; fi"
fi
SENTINEL_ABSENT=false
SENTINEL_ALTERNATE_LOGIN="$HOSTNAME"
if [[ "$SENTINEL_LOGIN" == "$HOSTNAME" ]]; then
  SENTINEL_ALTERNATE_LOGIN="${SSH_USER}@${HOSTNAME}"
fi

# During reimaging, the installer and installed OS may expose different host
# keys. Keep candidates separate until SSH, OS version, and the sentinel check pass.
while (( SECONDS < SSH_DEADLINE )); do
  if [[ -n "$SENTINEL_PATH" && "$SENTINEL_ABSENT" == false ]]; then
    # Either login can recognize the old filesystem using its trusted host key.
    for login in "$SENTINEL_LOGIN" "$SENTINEL_ALTERNATE_LOGIN"; do
      if run_probe "$SSH_DEADLINE" ssh "${SSH_PROBE_OPTIONS[@]}" \
          -o StrictHostKeyChecking=yes "$login" \
          "test -f '$SENTINEL_PATH'" >/dev/null 2>&1; then
        echo "Error: pre-image sentinel still exists on ${HOSTNAME}; the previous filesystem is still visible (checked as $login)." >&2
        exit 1
      elif [[ $? -eq 1 ]]; then
        SENTINEL_ABSENT=true
        break
      fi
    done
  fi

  SSH_CHECK_OPTIONS=("${SSH_PROBE_OPTIONS[@]}" -o StrictHostKeyChecking=accept-new)
  SSH_CANDIDATE_HOSTS=""
  if [[ "$VERIFY_REPLACEMENT_KEY" == true ]]; then
    SSH_CANDIDATE_HOSTS=$(mktemp "${TMPDIR:-/tmp}/moonshot-host-key.XXXXXX")
    SSH_CHECK_OPTIONS+=(-o "UserKnownHostsFile=${SSH_CANDIDATE_HOSTS}")
  fi
  if SSH_OUTPUT=$(run_probe "$SSH_DEADLINE" ssh "${SSH_CHECK_OPTIONS[@]}" \
      "${SSH_USER}@${HOSTNAME}" "$REMOTE_PROBE" 2>&1); then
    OBSERVED_OS=$(sed -n 's/^MOONSHOT_OS=//p' <<< "$SSH_OUTPUT")
    if grep -qx 'MOONSHOT_SENTINEL=present' <<< "$SSH_OUTPUT"; then
      if [[ -n "$SSH_CANDIDATE_HOSTS" ]]; then rm -f -- "$SSH_CANDIDATE_HOSTS"; fi
      echo "Error: pre-image sentinel still exists on ${HOSTNAME}; the previous filesystem is still visible." >&2
      exit 1
    fi
    if [[ "$OBSERVED_OS" != "$EXPECTED_OS" ]]; then
      if [[ -n "$SSH_CANDIDATE_HOSTS" ]]; then rm -f -- "$SSH_CANDIDATE_HOSTS"; fi
      echo "Error: expected ${EXPECTED_OS} on ${HOSTNAME}, found ${OBSERVED_OS:-an unknown OS}." >&2
      exit 1
    fi
    if [[ -n "$SSH_CANDIDATE_HOSTS" ]]; then
      if [[ -s "$SSH_CANDIDATE_HOSTS" ]]; then
        if [[ -f "$HOME/.ssh/known_hosts" ]] && ! ssh-keygen -R "$HOSTNAME" >/dev/null; then
          echo "Warning: could not remove the old SSH host key for ${HOSTNAME}." >&2
        fi
        if ! cat "$SSH_CANDIDATE_HOSTS" >> "$HOME/.ssh/known_hosts"; then
          rm -f -- "$SSH_CANDIDATE_HOSTS"
          echo "Error: could not save the verified host's SSH key." >&2
          exit 1
        fi
      fi
      rm -f -- "$SSH_CANDIDATE_HOSTS"
      if [[ -z "$SENTINEL_PATH" ]]; then
        echo "Verified ${EXPECTED_OS} on ${HOSTNAME}; fresh installation is unverified because no pre-image sentinel is available."
      else
        echo "Verified ${EXPECTED_OS} on ${HOSTNAME}; the pre-image sentinel is absent."
      fi
    else
      echo "Verified ${EXPECTED_OS} on ${HOSTNAME}."
    fi
    break
  fi
  if [[ -n "$SSH_CANDIDATE_HOSTS" ]]; then
    rm -f -- "$SSH_CANDIDATE_HOSTS"
  fi
  if [[ "$SSH_OUTPUT" == *"REMOTE HOST IDENTIFICATION HAS CHANGED"* || "$SSH_OUTPUT" == *"Host key verification failed"* ]]; then
    printf '%s\n' "$SSH_OUTPUT" >&2
    echo "SSH host key verification failed for ${HOSTNAME}; fix known_hosts before continuing." >&2
    exit 1
  fi
  printf '%s\n' "$SSH_OUTPUT" >&2
  if ! wait_for_readiness_retry "SSH authentication and OS check"; then
    break
  fi
done
if [[ "${OBSERVED_OS:-}" != "$EXPECTED_OS" ]]; then
  echo "Error: timed out waiting for authenticated SSH as ${SSH_USER}@${HOSTNAME}." >&2
  exit 1
fi
echo "SSH command functionality to ${HOSTNAME} verified."
echo ""

if [[ -n "${SKIP_CONVERGE:-}" ]]; then
  echo "SKIP_CONVERGE is set; ${HOSTNAME} is ready for manual work."
  echo "To deliver and converge later, run the oneshot wrapper with SKIP_REIMAGE=1."
  exit 0
fi

set -x

# deliver the bootstrap script to the host
#   e.g. ./deliver_linux.sh t-linux64-ms-023.test.releng.mdc1.mozilla.com gecko_t_linux_2404_talos
echo "Delivering bootstrap script to host..."
# deliver_linux.sh reads bootstrap_linux.sh and ronin_settings from its working
# directory. Stage links outside the checkout so it sees only the selected file.
DELIVERY_DIR=$(mktemp -d)
cleanup_delivery_dir() {
  [[ ! -L "$DELIVERY_DIR/bootstrap_linux.sh" ]] || unlink "$DELIVERY_DIR/bootstrap_linux.sh"
  [[ ! -L "$DELIVERY_DIR/ronin_settings" ]] || unlink "$DELIVERY_DIR/ronin_settings"
  rmdir "$DELIVERY_DIR"
}
trap cleanup_delivery_dir EXIT
ln -s "${RONIN_PUPPET_REPO_PATH}/provisioners/linux/bootstrap_linux.sh" "$DELIVERY_DIR/bootstrap_linux.sh"
if [[ -n "$RONIN_SETTINGS_PATH" ]]; then
  ln -s "$RONIN_SETTINGS_PATH" "$DELIVERY_DIR/ronin_settings"
fi
(cd "$DELIVERY_DIR" && "${RONIN_PUPPET_REPO_PATH}/provisioners/linux/deliver_linux.sh" "${HOSTNAME}" "${ROLE}")
cleanup_delivery_dir
trap - EXIT

read -r -d '' REMOTE_SCRIPT <<EOF || true
#!/usr/bin/env bash
set -e
sudo \\
  PUPPET_REPO=${ONESHOT_PUPPET_REPO:-} \\
  PUPPET_BRANCH=${ONESHOT_PUPPET_BRANCH:-} \\
  /tmp/bootstrap.sh
EOF

# run the script to converge the host
echo "Running bootstrap script on host to converge..."
set +x
finish_bootstrap
