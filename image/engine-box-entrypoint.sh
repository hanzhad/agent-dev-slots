#!/usr/bin/env bash
set -euo pipefail

# Unprivileged helper containers (--user <uid> --cap-drop ALL) pass straight through.
if [ "$(id -u)" != 0 ]; then
  exec "$@"
fi

ENGINE_USER=${ENGINE_USER:-user}
ENGINE_UID=${ENGINE_UID:-1000}
ENGINE_GID=${ENGINE_GID:-1000}
ENGINE_HOME=${ENGINE_HOME:-/home/$ENGINE_USER}
DOCKER_SOCK_GID=${DOCKER_SOCK_GID:-}
DEV_CONTAINER_HOME=${DEV_CONTAINER_HOME:-$ENGINE_HOME/.dev-containers}
DEV_CONTAINER_PROJECTS_ROOT=${DEV_CONTAINER_PROJECTS_ROOT:-$ENGINE_HOME/Projects}

# Preserve Alpine system accounts (root, sshd); idempotently register ENGINE_GID,
# DOCKER_SOCK_GID (with ENGINE_USER membership), ENGINE_USER (/bin/bash), and '*'.
register_group_member() {
  local gid="$1" default_name="$2" member="${3:-}"
  local tmp line found=0 name pw g members
  tmp=$(mktemp)
  while IFS=: read -r name pw g members || [ -n "$name" ]; do
    if [ "$g" = "$gid" ]; then
      found=1
      if [ -n "$member" ]; then
        case ",$members," in
          *,"$member",*) ;;
          ,,) members="$member" ;;
          *) members="$members,$member" ;;
        esac
      fi
    fi
    printf '%s:%s:%s:%s\n' "$name" "$pw" "$g" "$members" >>"$tmp"
  done </etc/group
  if [ "$found" = 0 ]; then
    local grp_name="$default_name"
    if grep -q "^${grp_name}:" /etc/group 2>/dev/null; then
      grp_name="${default_name}-${gid}"
    fi
    printf '%s:x:%s:%s\n' "$grp_name" "$gid" "$member" >>"$tmp"
  fi
  cat "$tmp" >/etc/group
  rm -f "$tmp"
}

register_group_member "$ENGINE_GID" "$ENGINE_USER" ""
if [ -n "$DOCKER_SOCK_GID" ] && [ "$DOCKER_SOCK_GID" != "$ENGINE_GID" ]; then
  register_group_member "$DOCKER_SOCK_GID" "dockersock" "$ENGINE_USER"
fi

if [ "$ENGINE_UID" != 0 ]; then
  tmp_pw=$(mktemp)
  awk -F: -v u="$ENGINE_USER" -v uid="$ENGINE_UID" '$1 != u && $3 != uid' /etc/passwd >"$tmp_pw"
  printf '%s:x:%s:%s:%s:%s:/bin/bash\n' \
    "$ENGINE_USER" "$ENGINE_UID" "$ENGINE_GID" "$ENGINE_USER" "$ENGINE_HOME" >>"$tmp_pw"
  cat "$tmp_pw" >/etc/passwd
  rm -f "$tmp_pw"

  tmp_sh=$(mktemp)
  awk -F: -v u="$ENGINE_USER" '$1 != u' /etc/shadow >"$tmp_sh"
  printf '%s:*:19000:0:99999:7:::\n' "$ENGINE_USER" >>"$tmp_sh"
  chmod 0640 "$tmp_sh"
  cat "$tmp_sh" >/etc/shadow
  rm -f "$tmp_sh"
fi

mkdir -p \
  "$DEV_CONTAINER_PROJECTS_ROOT" \
  "$DEV_CONTAINER_HOME" \
  "$ENGINE_HOME" \
  "$ENGINE_HOME/.ssh" \
  "$DEV_CONTAINER_HOME/ssh"

chown "$ENGINE_UID:$ENGINE_GID" \
  "$DEV_CONTAINER_PROJECTS_ROOT" \
  "$DEV_CONTAINER_HOME" \
  "$ENGINE_HOME" \
  "$ENGINE_HOME/.ssh" \
  "$DEV_CONTAINER_HOME/ssh"

chmod 0700 "$ENGINE_HOME/.ssh" "$DEV_CONTAINER_HOME/ssh"
if [ -f "$DEV_CONTAINER_HOME/ssh/authorized_keys" ]; then
  chown "$ENGINE_UID:$ENGINE_GID" "$DEV_CONTAINER_HOME/ssh/authorized_keys"
  chmod 0600 "$DEV_CONTAINER_HOME/ssh/authorized_keys"
fi

# Persist Ed25519 host key in a root:root 0700 directory (never ENGINE_UID-writable).
host_key_dir="$DEV_CONTAINER_HOME/ssh-host"
host_key="$host_key_dir/ssh_host_ed25519_key"
mkdir -p "$host_key_dir"
chown 0:0 "$host_key_dir"
chmod 0700 "$host_key_dir"
if [ ! -f "$host_key" ]; then
  ssh-keygen -q -N "" -t ed25519 -f "$host_key"
fi
chown 0:0 "$host_key" "$host_key.pub"
chmod 0600 "$host_key"
chmod 0644 "$host_key.pub"

mkdir -p /var/empty /run/sshd /etc/ssh/sshd_config.d
chmod 0755 /var/empty

cat >/etc/ssh/sshd_config.d/engine-box.conf <<EOF
Port 2222
PidFile /run/sshd/sshd.pid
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
PermitUserEnvironment yes
EOF

# Write expanded literal KEY=VALUE pairs (zero $VAR references) for OpenSSH and login shells.
expanded_path="/usr/local/sbin:/usr/local/bin:${ENGINE_HOME}/.local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ssh_env="$ENGINE_HOME/.ssh/environment"
prof_env="/etc/profile.d/zz-dev-container-engine.sh"

{
  printf 'HOME=%s\n' "$ENGINE_HOME"
  printf 'PATH=%s\n' "$expanded_path"
  printf 'DEV_CONTAINER_HOME=%s\n' "$DEV_CONTAINER_HOME"
  printf 'DEV_CONTAINER_PROJECTS_ROOT=%s\n' "$DEV_CONTAINER_PROJECTS_ROOT"
  printf 'DOCKER_BUILDKIT=%s\n' "${DOCKER_BUILDKIT:-1}"
  printf 'BUILDX_NO_DEFAULT_ATTESTATIONS=%s\n' "${BUILDX_NO_DEFAULT_ATTESTATIONS:-1}"
  for var in \
    DEV_CONTAINER_PROJECTS_MODE \
    DEV_CONTAINER_PROJECTS_VOLUME \
    DEV_CONTAINER_ENGINE_IMAGE \
    DEV_CONTAINER_SCHEDULE_FAST \
    DEV_CONTAINER_SCHEDULE_SLOW \
    DEV_CONTAINER_SCHEDULE_TICK \
    DOCKER_HOST
  do
    val=${!var:-}
    [ -z "$val" ] || printf '%s=%s\n' "$var" "$val"
  done
} >"$ssh_env"
chown "$ENGINE_UID:$ENGINE_GID" "$ssh_env"
chmod 0600 "$ssh_env"

{
  printf 'export HOME=%q\n' "$ENGINE_HOME"
  printf 'export PATH=%q\n' "$expanded_path"
  printf 'export DEV_CONTAINER_HOME=%q\n' "$DEV_CONTAINER_HOME"
  printf 'export DEV_CONTAINER_PROJECTS_ROOT=%q\n' "$DEV_CONTAINER_PROJECTS_ROOT"
  printf 'export DOCKER_BUILDKIT=%q\n' "${DOCKER_BUILDKIT:-1}"
  printf 'export BUILDX_NO_DEFAULT_ATTESTATIONS=%q\n' "${BUILDX_NO_DEFAULT_ATTESTATIONS:-1}"
  for var in \
    DEV_CONTAINER_PROJECTS_MODE \
    DEV_CONTAINER_PROJECTS_VOLUME \
    DEV_CONTAINER_ENGINE_IMAGE \
    DEV_CONTAINER_SCHEDULE_FAST \
    DEV_CONTAINER_SCHEDULE_SLOW \
    DEV_CONTAINER_SCHEDULE_TICK \
    DOCKER_HOST
  do
    val=${!var:-}
    [ -z "$val" ] || printf 'export %s=%q\n' "$var" "$val"
  done
} >"$prof_env"
chmod 0644 "$prof_env"

# If invoked with a custom command other than the default schedule, run it as ENGINE_USER.
if [ $# -gt 0 ] && [ "$*" != "dev-container schedule run" ]; then
  exec su-exec "$ENGINE_USER" "$@"
fi

git config --system --add safe.directory '*'

/usr/sbin/sshd -D -e -f /etc/ssh/sshd_config.d/engine-box.conf &
sshd_pid=$!

su-exec "$ENGINE_USER" dev-container schedule run &
sched_pid=$!

cleanup() {
  kill -TERM "$sshd_pid" "$sched_pid" 2>/dev/null || true
  wait "$sshd_pid" "$sched_pid" 2>/dev/null || true
}
trap 'cleanup; exit 0' TERM INT

set +e
wait -n "$sshd_pid" "$sched_pid"
rc=$?
set -e
cleanup
if [ "$rc" -eq 0 ]; then
  rc=1
fi
exit "$rc"
