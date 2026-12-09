# shellcheck shell=bash disable=SC2034,SC2154

# How the engine's own git and gh calls on the host authenticate. The project's
# FORGE_AUTH credential (the token in FORGE_AUTH_FILE, or an App installation
# token minted from it) is the only one used for https://github.com, and a call
# can never stop to ask for one:
#
#   - git gets the credential from a helper, defined here, that answers only for
#     protocol https and host github.com. The helper reads the secret from the
#     call's environment, so the secret is never in an argument, a file or a log.
#     The configuration reaches git through GIT_CONFIG_COUNT/KEY/VALUE, which
#     leaves the argument list as the caller wrote it.
#   - the owner's own helpers and askpass program are reset for that origin, so
#     what the project holds is what is used; GIT_TERMINAL_PROMPT=0 and a
#     failing GIT_ASKPASS make "no credential" an error, not a question.
#   - hooks are switched off in a call that carries the secret: a slot's hook is
#     the slot's, and this runs on the host.
#
# With no FORGE_AUTH there is nothing to supply: git and gh run as before, still
# unable to prompt, and a failure says what to set (forge_credential_hint).
# Messages name settings and files, never a value.

FORGE_HOST_ORIGIN="https://github.com"
FORGE_HOST_SECRET=""
FORGE_HOST_STATE=""
FORGE_HINT_SHOWN=0

# shellcheck disable=SC2016
FORGE_HOST_HELPER='!f() { [ "$1" = get ] || exit 0; p=; h=; while IFS= read -r l; do case $l in protocol=*) p=${l#protocol=};; host=*) h=${l#host=};; esac; done; [ "$p" = https ] && [ "$h" = github.com ] || exit 0; printf "username=x-access-token\npassword=%s\n" "$FORGE_HOST_SECRET"; }; f'

forge_credential_hint() {
  echo "no forge credential for ${SLOT_PROJECT_PREFIX:-this project}: set FORGE_AUTH (token or app) and FORGE_AUTH_FILE in project.env — host-side git and gh calls to $FORGE_HOST_ORIGIN use that credential and no other."
}

# The hint, once per process, and only when DIR's origin is one this credential
# would have served and the project has none. It reads FORGE_AUTH, not the load
# state: the call that failed often ran in a $(...), where the state is lost.
forge_hint_for() {
  [[ -z "${FORGE_AUTH:-}" ]] || return 0
  (( FORGE_HINT_SHOWN == 0 )) || return 0
  local url; url=$(git -C "$1" remote get-url origin 2>/dev/null) || return 0
  [[ "$url" == "$FORGE_HOST_ORIGIN"/* ]] || return 0
  FORGE_HINT_SHOWN=1
  forge_credential_hint >&2
}

forge_host_app_token() {
  ( agent_installation_token >&2 && printf '%s' "$AGENT_TOKEN" )
}

forge_ram_dir() {
  printf '%s' "${DEV_CONTAINER_RUN_DIR:-/run/dev-container}"
}

forge_ram_gh_token() {
  local file="$(forge_ram_dir)/gh-token" tok=""
  [[ -f "$file" ]] || return 1
  IFS= read -r tok <"$file" 2>/dev/null || true
  tok=${tok%$'\r'}
  [[ -n "$tok" ]] || return 1
  printf '%s' "$tok"
}

cmd_auth_unlock() {
  local mode="" proj_name=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --gh)
        [[ -z "$mode" ]] || die "auth-unlock: pass either --gh or --project <name>"
        mode=gh
        shift ;;
      --project)
        [[ $# -ge 2 ]] || die "auth-unlock: --project requires a name"
        [[ -z "$mode" ]] || die "auth-unlock: pass either --gh or --project <name>"
        mode=project
        proj_name="$2"
        shift 2 ;;
      --project=*)
        [[ -z "$mode" ]] || die "auth-unlock: pass either --gh or --project <name>"
        mode=project
        proj_name="${1#--project=}"
        shift ;;
      *)
        die "Usage: $CALLER auth-unlock [--gh | --project <name>]" ;;
    esac
  done
  [[ -n "$mode" ]] || die "Usage: $CALLER auth-unlock [--gh | --project <name>]"
  if [[ "$mode" == project ]]; then
    [[ "$proj_name" =~ ^[A-Za-z0-9._-]+$ ]] || die "auth-unlock: invalid project name"
  fi

  local payload=""
  payload=$(cat)
  [[ -n "${payload//[[:space:]]/}" ]] || die "auth-unlock: empty secret on stdin"

  local run_dir dest tmp
  run_dir=$(forge_ram_dir)
  mkdir -p -m 700 "$run_dir"
  if [[ "$mode" == gh ]]; then
    dest="$run_dir/gh-token"
    payload=${payload%$'\n'}
    payload=${payload%$'\r'}
  else
    dest="$run_dir/project-$proj_name"
  fi
  tmp=$(umask 077; mktemp "$run_dir/.unlock.XXXXXX") || die "auth-unlock: cannot create temp file in $run_dir"
  if [[ "$mode" == gh ]]; then
    printf '%s\n' "$payload" >"$tmp"
  else
    printf '%s' "$payload" >"$tmp"
  fi
  chmod 600 "$tmp"
  mv -f "$tmp" "$dest"
}

# Sets FORGE_HOST_SECRET. 0: loaded. 1: the project has no FORGE_AUTH. 2: it has
# one and the secret could not be had; the reason is on stderr.
forge_host_credential_load() {
  case "$FORGE_HOST_STATE" in ready) return 0 ;; none) return 1 ;; failed) return 2 ;; esac
  FORGE_HOST_SECRET=""
  case "${FORGE_AUTH:-}" in
    "") FORGE_HOST_STATE=none; return 1 ;;
    token)
      FORGE_HOST_SECRET=$(forge_ram_gh_token) || FORGE_HOST_SECRET=""
      if [[ -z "$FORGE_HOST_SECRET" ]]; then
        FORGE_HOST_SECRET=$(auth_value GH_TOKEN) || FORGE_HOST_SECRET=""
      fi
      if [[ -z "$FORGE_HOST_SECRET" ]]; then
        echo "FORGE_AUTH=token: $(agent_auth_file) is missing: GH_TOKEN — host-side git and gh need it; add it there." >&2
      fi ;;
    app)
      FORGE_HOST_SECRET=$(forge_host_app_token) || FORGE_HOST_SECRET="" ;;
    *)
      echo "FORGE_AUTH=$FORGE_AUTH has no host-side credential rule" >&2 ;;
  esac
  if [[ -z "$FORGE_HOST_SECRET" ]]; then FORGE_HOST_STATE=failed; return 2; fi
  FORGE_HOST_STATE=ready
}

# Does this git call go to FORGE_HOST_ORIGIN: a URL among its arguments, or the
# origin of the checkout it names with -C. Anything else (a local path, ssh,
# another host) is none of this credential's business and is not touched.
forge_git_targets_forge() {
  local dir=. prev="" a url
  for a in "$@"; do
    [[ "$a" != "$FORGE_HOST_ORIGIN"/* ]] || return 0
    [[ "$prev" != -C ]] || dir=$a
    prev=$a
  done
  url=$(git -C "$dir" remote get-url origin 2>/dev/null) || return 1
  [[ "$url" == "$FORGE_HOST_ORIGIN"/* ]]
}

# git, as the host runs it for the engine: forge_git -C DIR fetch ... Same
# arguments, same exit status as git.
forge_git() {
  if ! forge_git_targets_forge "$@"; then
    GIT_TERMINAL_PROMPT=0 git "$@"
    return
  fi
  local rc=0
  forge_host_credential_load || rc=$?
  (
    local base=${GIT_CONFIG_COUNT:-0} n
    [[ "$base" =~ ^[0-9]+$ ]] || base=0
    export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/false
    export "GIT_CONFIG_KEY_$base=credential.$FORGE_HOST_ORIGIN.helper" "GIT_CONFIG_VALUE_$base="
    n=$((base + 1))
    if (( rc == 0 )); then
      export "GIT_CONFIG_KEY_$n=credential.$FORGE_HOST_ORIGIN.helper" "GIT_CONFIG_VALUE_$n=$FORGE_HOST_HELPER"
      export "GIT_CONFIG_KEY_$((n + 1))=core.hooksPath" "GIT_CONFIG_VALUE_$((n + 1))=/dev/null"
      n=$((n + 2))
      export FORGE_HOST_SECRET
    fi
    export GIT_CONFIG_COUNT=$n
    exec git "$@"
  )
}

forge_container_env_none() {
  FORGE_CONTAINER_ENV=(--env=GIT_TERMINAL_PROMPT=0 --env=GIT_ASKPASS=/bin/false)
  FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_KEY_0=safe.directory" "--env=GIT_CONFIG_VALUE_0=*")
  FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_KEY_1=credential.$FORGE_HOST_ORIGIN.helper" "--env=GIT_CONFIG_VALUE_1=")
  FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_COUNT=2")
}

# The docker arguments that give a container the same git credential forge_git
# gives the host, in FORGE_CONTAINER_ENV. Only the name travels for the secret
# (--env=FORGE_HOST_SECRET): docker reads the value from its own environment, so
# it is in no argument, file, image or log. The caller exports FORGE_HOST_SECRET
# for the docker call alone, in a subshell. Returns 2 when the project has a
# credential it could not produce, else 0 (no FORGE_AUTH is not an error: the
# container then runs unable to prompt, like forge_git). With a URL as $1 that is
# not on the forge, the credential is not loaded at all, as forge_git leaves such
# a call alone: nothing is minted for a clone that cannot use it.
forge_container_env() {
  local rc=0 n=2
  if [[ -n "${1:-}" && "$1" != "$FORGE_HOST_ORIGIN"/* ]]; then
    rc=1
  else
    forge_host_credential_load || rc=$?
  fi
  FORGE_CONTAINER_ENV=(--env=GIT_TERMINAL_PROMPT=0 --env=GIT_ASKPASS=/bin/false)
  FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_KEY_0=safe.directory" "--env=GIT_CONFIG_VALUE_0=*")
  FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_KEY_1=credential.$FORGE_HOST_ORIGIN.helper" "--env=GIT_CONFIG_VALUE_1=")
  if (( rc == 0 )); then
    FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_KEY_2=credential.$FORGE_HOST_ORIGIN.helper" "--env=GIT_CONFIG_VALUE_2=$FORGE_HOST_HELPER")
    FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_KEY_3=core.hooksPath" "--env=GIT_CONFIG_VALUE_3=/dev/null")
    FORGE_CONTAINER_ENV+=(--env=FORGE_HOST_SECRET)
    n=4
  fi
  FORGE_CONTAINER_ENV+=("--env=GIT_CONFIG_COUNT=$n")
  (( rc != 2 )) || return 2
  return 0
}

# gh, with the project's credential in place of whatever the owner is logged in
# as. A credential the project configured but cannot produce stops the call.
forge_gh() {
  local rc=0
  forge_host_credential_load || rc=$?
  (( rc != 2 )) || return 1
  (
    export GH_PROMPT_DISABLED=1
    (( rc != 0 )) || export GH_TOKEN="$FORGE_HOST_SECRET"
    exec gh "$@"
  )
}
