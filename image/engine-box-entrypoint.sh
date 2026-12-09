#!/usr/bin/env bash
set -euo pipefail

# Immediate non-root passthrough for unprivileged helper containers
# (slot_helper_run, expose-hold, fs --main, etc.).
if [[ "$(id -u)" != 0 ]]; then
  exec "$@"
fi

ENGINE_USER=${ENGINE_USER:-dev}
ENGINE_UID=${ENGINE_UID:-1000}
ENGINE_GID=${ENGINE_GID:-1000}
ENGINE_HOME=${HOME:-/home/$ENGINE_USER}
DEV_CONTAINER_HOME=${DEV_CONTAINER_HOME:-$ENGINE_HOME/.dev-containers}
DEV_CONTAINER_PROJECTS_ROOT=${DEV_CONTAINER_PROJECTS_ROOT:-$ENGINE_HOME/Projects}
DEV_CONTAINER_PROJECTS_MODE=${DEV_CONTAINER_PROJECTS_MODE:-volume}
DEV_CONTAINER_PROJECTS_VOLUME=${DEV_CONTAINER_PROJECTS_VOLUME:-}
DOCKER_SOCK_GID=${DOCKER_SOCK_GID:-}

# Preserve Alpine system accounts (root, sshd); idempotently register ENGINE_USER.
if [[ "$ENGINE_USER" != root && "$ENGINE_USER" != sshd ]]; then
  tmp_passwd=$(mktemp)
  awk -F: -v u="$ENGINE_USER" '$1 != u' /etc/passwd >"$tmp_passwd"
  printf '%s:x:%s:%s:%s:%s:/bin/bash\n' \
    "$ENGINE_USER" "$ENGINE_UID" "$ENGINE_GID" "$ENGINE_USER" "$ENGINE_HOME" >>"$tmp_passwd"
  cat "$tmp_passwd" >/etc/passwd
  rm -f "$tmp_passwd"
  chmod 0644 /etc/passwd

  if [[ -f /etc/shadow ]]; then
    tmp_shadow=$(mktemp)
    awk -F: -v u="$ENGINE_USER" '$1 != u' /etc/shadow >"$tmp_shadow"
    printf '%s:*:19000:0:99999:7:::\n' "$ENGINE_USER" >>"$tmp_shadow"
    cat "$tmp_shadow" >/etc/shadow
    rm -f "$tmp_shadow"
    chmod 0640 /etc/shadow
  fi
fi

# Register ENGINE_GID and DOCKER_SOCK_GID (with ENGINE_USER membership) in /etc/group.
if ! awk -F: -v g="$ENGINE_GID" '$3 == g { found=1 } END { exit !found }' /etc/group; then
  printf '%s:x:%s:\n' "$ENGINE_USER" "$ENGINE_GID" >>/etc/group
fi
if [[ -n "$DOCKER_SOCK_GID" && "$DOCKER_SOCK_GID" != "$ENGINE_GID" ]]; then
  tmp_group=$(mktemp)
  if awk -F: -v g="$DOCKER_SOCK_GID" '$3 == g { found=1 } END { exit !found }' /etc/group; then
    awk -F: -v OFS=: -v g="$DOCKER_SOCK_GID" -v u="$ENGINE_USER" '
      $3 == g {
        n = split($4, m, ",")
        has = 0
        for (i = 1; i <= n; i++) if (m[i] == u) has = 1
        if (!has) $4 = ($4 == "" ? u : $4 "," u)
      }
      { print }
    ' /etc/group >"$tmp_group"
    cat "$tmp_group" >/etc/group
  else
    cat /etc/group >"$tmp_group"
    printf 'docker:x:%s:%s\n' "$DOCKER_SOCK_GID" "$ENGINE_USER" >>"$tmp_group"
    cat "$tmp_group" >/etc/group
  fi
  rm -f "$tmp_group"
fi
chmod 0644 /etc/group

# Ensure directories and ownership.
mkdir -p "$DEV_CONTAINER_PROJECTS_ROOT" "$DEV_CONTAINER_HOME" "$DEV_CONTAINER_HOME/ssh" \
  "$ENGINE_HOME" "$ENGINE_HOME/.ssh" /run/dev-container
chown "$ENGINE_UID:$ENGINE_GID" "$DEV_CONTAINER_PROJECTS_ROOT" "$DEV_CONTAINER_HOME" \
  "$DEV_CONTAINER_HOME/ssh" "$ENGINE_HOME" "$ENGINE_HOME/.ssh" /run/dev-container
chmod 0700 "$ENGINE_HOME/.ssh" "$DEV_CONTAINER_HOME/ssh" /run/dev-container
if [[ -f "$DEV_CONTAINER_HOME/ssh/authorized_keys" ]]; then
  chown "$ENGINE_UID:$ENGINE_GID" "$DEV_CONTAINER_HOME/ssh/authorized_keys"
  chmod 0600 "$DEV_CONTAINER_HOME/ssh/authorized_keys"
fi

# Persist Ed25519 host key in a root:root 0700 directory (never in an ENGINE_UID-writable dir).
host_key_dir="$DEV_CONTAINER_HOME/ssh-host"
host_key="$host_key_dir/ssh_host_ed25519_key"
mkdir -p "$host_key_dir"
chown 0:0 "$host_key_dir"
chmod 0700 "$host_key_dir"
if [[ ! -f "$host_key" ]]; then
  ssh-keygen -q -t ed25519 -N "" -f "$host_key"
fi
chown 0:0 "$host_key" "${host_key}.pub"
chmod 0600 "$host_key"
chmod 0644 "${host_key}.pub"

# Configure sshd drop-in on port 2222.
mkdir -p /etc/ssh/sshd_config.d /run/sshd
cat >/etc/ssh/sshd_config.d/engine-box.conf <<EOF
Port 2222
HostKey $host_key
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
PermitRootLogin no
AllowUsers $ENGINE_USER
AllowAgentForwarding no
X11Forwarding no
AllowTcpForwarding local
GatewayPorts no
ClientAliveInterval 30
ClientAliveCountMax 6
AuthorizedKeysFile $DEV_CONTAINER_HOME/ssh/authorized_keys
PermitUserEnvironment PATH,HOME,DEV_CONTAINER_HOME,DEV_CONTAINER_PROJECTS_ROOT,DEV_CONTAINER_PROJECTS_MODE,DEV_CONTAINER_PROJECTS_VOLUME,HANDBOOK_ENGINE_ROOT,GH_CONFIG_DIR
EOF
chmod 0644 /etc/ssh/sshd_config.d/engine-box.conf

# Write expanded literal KEY=VALUE pairs (no $VAR references) to ~/.ssh/environment and /etc/profile.d.
box_path="/usr/local/sbin:/usr/local/bin:${ENGINE_HOME}/.local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ssh_env="$ENGINE_HOME/.ssh/environment"
: >"$ssh_env"
write_env_pair() {
  local key="$1" val="$2"
  printf '%s=%s\n' "$key" "$val" >>"$ssh_env"
}
write_env_pair PATH "$box_path"
write_env_pair HOME "$ENGINE_HOME"
write_env_pair DEV_CONTAINER_HOME "$DEV_CONTAINER_HOME"
write_env_pair DEV_CONTAINER_PROJECTS_ROOT "$DEV_CONTAINER_PROJECTS_ROOT"
write_env_pair DEV_CONTAINER_PROJECTS_MODE "$DEV_CONTAINER_PROJECTS_MODE"
[[ -z "$DEV_CONTAINER_PROJECTS_VOLUME" ]] || write_env_pair DEV_CONTAINER_PROJECTS_VOLUME "$DEV_CONTAINER_PROJECTS_VOLUME"
[[ -z "${HANDBOOK_ENGINE_ROOT:-}" ]] || write_env_pair HANDBOOK_ENGINE_ROOT "$HANDBOOK_ENGINE_ROOT"
[[ -z "${GH_CONFIG_DIR:-}" ]] || write_env_pair GH_CONFIG_DIR "$GH_CONFIG_DIR"
chown "$ENGINE_UID:$ENGINE_GID" "$ssh_env"
chmod 0600 "$ssh_env"

profile_env="/etc/profile.d/zz-dev-container-engine.sh"
mkdir -p /etc/profile.d
: >"$profile_env"
while IFS='=' read -r k v; do
  [[ -n "$k" ]] || continue
  printf "export %s='%s'\n" "$k" "${v//\'/\'\\\'\'}" >>"$profile_env"
done <"$ssh_env"
chmod 0644 "$profile_env"

# Supervise sshd and the schedule daemon; exit non-zero if either dies.
/usr/sbin/sshd -D -e &
sshd_pid=$!

su-exec "$ENGINE_USER" "$@" &
sched_pid=$!

term_handler() {
  kill -TERM "$sshd_pid" "$sched_pid" 2>/dev/null || true
}
trap term_handler TERM INT

set +e
wait -n "$sshd_pid" "$sched_pid"
rc=$?
set -e
kill -TERM "$sshd_pid" "$sched_pid" 2>/dev/null || true
wait "$sshd_pid" "$sched_pid" 2>/dev/null || true
if [[ "$rc" -eq 0 ]]; then
  rc=1
fi
exit "$rc"
