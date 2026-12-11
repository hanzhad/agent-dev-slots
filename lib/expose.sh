# shellcheck shell=bash disable=SC2034,SC2154

# Pure Core: parse "<port>" -> "127.0.0.1 <port>" or "<svc>:<port>" -> "<svc> <port>".
expose_parse_target() {
  local raw="${1:-}" host="127.0.0.1" port=""
  [[ -n "$raw" ]] || { echo "expose: target cannot be empty" >&2; return 1; }
  if [[ "$raw" == *:* ]]; then
    host=${raw%%:*}
    port=${raw#*:}
    [[ "$port" != *:* ]] || { echo "expose: invalid target '$raw'" >&2; return 1; }
    [[ "$host" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || {
      echo "expose: invalid service name '$host' in '$raw'" >&2
      return 1
    }
  else
    port="$raw"
  fi
  if [[ ! "$port" =~ ^[1-9][0-9]*$ ]] || (( port < 1 || port > 65535 )); then
    echo "expose: invalid port '$port' in '$raw' (expected 1..65535)" >&2
    return 1
  fi
  printf '%s %s\n' "$host" "$port"
}

# Pure Core: list candidate host ports from unused offsets in slot-<idx>'s block.
expose_candidate_ports() {
  local idx="$1"
  local port_base="${2:-${SLOT_PORT_BASE:-42000}}"
  local port_block="${3:-${SLOT_PORT_BLOCK:-16}}"
  local used_spec="${4:-${SLOT_PORT_NAMES:-SSH_PORT NOVNC_PORT VITE_DEV_PORT}}"
  local forbidden="${5:-${SLOT_FORBIDDEN_PORTS:-}}"
  [[ "$idx" =~ ^[1-9][0-9]*$ ]] || return 1

  local used_count=0
  if [[ "$used_spec" =~ ^[0-9]+$ ]]; then
    used_count=$used_spec
  else
    local -a names=()
    read -ra names <<<"$used_spec"
    used_count=${#names[@]}
  fi

  local -a forb_list=()
  read -ra forb_list <<<"$forbidden"
  local k p f is_forb found=0
  for (( k = used_count; k < port_block; k++ )); do
    p=$(( port_base + idx * port_block + k ))
    is_forb=0
    for f in ${forb_list[@]+"${forb_list[@]}"}; do
      if [[ "$p" == "$f" ]]; then
        is_forb=1
        break
      fi
    done
    (( is_forb )) && continue
    printf '%s\n' "$p"
    found=1
  done
  (( found ))
}

expose_pick_bridge_port() {
  python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'
}

expose_resolve_app_cid() {
  local sid="$1"
  local app_svc app_cid
  app_svc=$(container_service_of "" "$sid" 2>/dev/null) || app_svc=""
  if [[ -n "$app_svc" ]]; then
    app_cid=$(slot_compose "" "$sid" ps --status running -q "$app_svc" 2>/dev/null | head -n1 || true)
  else
    app_cid=$(slot_compose "" "$sid" ps --status running -q 2>/dev/null | head -n1 || true)
  fi
  [[ -n "$app_cid" ]] || return 1
  printf '%s\n' "$app_cid"
}

expose_validate_slot_lease() {
  local name="$1" for_holder="$2" have_for="$3"
  local sid
  sid=$(slot_id_of "$name")

  idle_limit_load
  slot_exists "$sid" || die "no slot '$name' — 'expose' only acts on a slot that already exists."
  slot_is_ours "$sid" || die "'$name': not this project's own slot."
  sid_is_this_projects "$sid" || die "'$name': not this project's own slot."

  local lease
  lease=$(lease_file_of "$sid")
  if [[ ! -f "$lease" ]]; then
    if [[ -f "$(parked_file_of "$sid")" ]]; then
      die "'$sid' is parked, not leased — 'expose' must not touch a slot nobody holds."
    fi
    die "'$sid' is not leased — 'expose' must not touch a slot nobody holds."
  fi
  [[ -z "$(lease_field "$lease" setup)" ]] || die "'$sid' is still being created."
  lease_is_live "$lease" || die "lease on '$sid' is not live."

  if (( have_for )); then
    local holder
    holder=$(lease_field "$lease" holder)
    [[ "$for_holder" == "$holder" ]] || die "refusing expose on '$sid' — it is leased to '$holder', not '$for_holder'."
  fi
}

expose_cleanup_slot_helpers() {
  local sid="$1"
  [[ -n "$sid" ]] || return 0
  local cids
  cids=$(docker ps -aq --filter "label=dev-container.expose-sid=$sid" 2>/dev/null || true)
  if [[ -n "$cids" ]]; then
    # shellcheck disable=SC2086
    docker rm -f $cids >/dev/null 2>&1 || true
  fi
}

cmd_expose_plan() {
  local name="" target="" for_holder="" have_for=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --for)
        shift
        [[ $# -gt 0 && -n "${1:-}" ]] || die "expose-plan: --for needs a value"
        for_holder="$1"
        have_for=1
        ;;
      -*)
        die "expose-plan: unknown flag '$1'"
        ;;
      *)
        if [[ -z "$name" ]]; then
          name="$1"
        elif [[ -z "$target" ]]; then
          target="$1"
        else
          die "expose-plan: unexpected argument '$1'"
        fi
        ;;
    esac
    shift
  done

  [[ -n "$name" && -n "$target" ]] || die "expose-plan requires: $CALLER expose-plan <slot> <[svc:]port> [--for <holder>]"

  local parsed_target target_host target_port
  parsed_target=$(expose_parse_target "$target") || die "expose-plan: invalid target '$target' — expected <port> or <service>:<port>"
  read -r target_host target_port <<<"$parsed_target"

  valid_name "$name"
  name=$(slot_name_of "$name")
  local sid
  sid=$(slot_id_of "$name")

  expose_validate_slot_lease "$name" "$for_holder" "$have_for"

  local app_cid
  app_cid=$(expose_resolve_app_cid "$sid") || die "'$name' is not running — start it before exposing ports."

  local idx
  idx=$(slot_index_of "$name") || die "'$name' is not a numbered slot (slot-<n>)."

  local extra_forbidden="$SLOT_FORBIDDEN_PORTS" ports_file pf_k pf_v
  ports_file=$(slot_ports_file "$sid")
  if [[ -f "$ports_file" ]]; then
    while IFS='=' read -r pf_k pf_v || [[ -n "$pf_k" ]]; do
      [[ "$pf_v" =~ ^[1-9][0-9]*$ ]] && extra_forbidden="${extra_forbidden:+$extra_forbidden }$pf_v"
    done <"$ports_file"
  fi

  local candidates
  candidates=$(expose_candidate_ports "$idx" "$SLOT_PORT_BASE" "$SLOT_PORT_BLOCK" "$SLOT_PORT_NAMES" "$extra_forbidden") \
    || die "no free expose ports remain in slot '$name' block (all offsets used or forbidden)."

  local bridge_port
  bridge_port=$(expose_pick_bridge_port) || die "could not allocate an engine loopback bridge port."

  activity_stamp "$sid" run

  printf 'app_cid=%s\n' "$app_cid"
  printf 'bridge_port=%s\n' "$bridge_port"
  printf 'target_host=%s\n' "$target_host"
  printf 'target_port=%s\n' "$target_port"
  local hp
  while IFS= read -r hp; do
    [[ -n "$hp" ]] && printf 'host_port=%s\n' "$hp"
  done <<<"$candidates"
}

cmd_expose_hold() {
  local name="" target="" bridge_port="" for_holder="" have_for=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --bridge-port)
        shift
        [[ $# -gt 0 && -n "${1:-}" ]] || die "expose-hold: --bridge-port needs a value"
        bridge_port="$1"
        ;;
      --for)
        shift
        [[ $# -gt 0 && -n "${1:-}" ]] || die "expose-hold: --for needs a value"
        for_holder="$1"
        have_for=1
        ;;
      -*)
        die "expose-hold: unknown flag '$1'"
        ;;
      *)
        if [[ -z "$name" ]]; then
          name="$1"
        elif [[ -z "$target" ]]; then
          target="$1"
        else
          die "expose-hold: unexpected argument '$1'"
        fi
        ;;
    esac
    shift
  done

  [[ -n "$name" && -n "$target" ]] || die "expose-hold requires: $CALLER expose-hold <slot> <[svc:]port> [--bridge-port <port>] [--for <holder>]"

  local parsed_target target_host target_port
  parsed_target=$(expose_parse_target "$target") || die "expose-hold: invalid target '$target' — expected <port> or <service>:<port>"
  read -r target_host target_port <<<"$parsed_target"

  valid_name "$name"
  name=$(slot_name_of "$name")
  local sid
  sid=$(slot_id_of "$name")

  expose_validate_slot_lease "$name" "$for_holder" "$have_for"

  local app_cid
  app_cid=$(expose_resolve_app_cid "$sid") || die "'$name' is not running — start it before exposing ports."

  if [[ -z "$bridge_port" ]]; then
    bridge_port=$(expose_pick_bridge_port) || die "could not allocate an engine loopback bridge port."
  fi
  [[ "$bridge_port" =~ ^[1-9][0-9]*$ ]] || die "expose-hold: invalid bridge port '$bridge_port'"

  local session_id helper_image helper_cid
  session_id=$(cat /proc/sys/kernel/random/uuid 2>/dev/null || python3 -c 'import uuid; print(uuid.uuid4())')
  helper_image=$(docker inspect --format '{{.Config.Image}}' "$app_cid" 2>/dev/null || true)
  [[ -n "$helper_image" ]] || helper_image="${DEV_CONTAINER_ENGINE_IMAGE:-alpine:latest}"

  helper_cid=$(docker run -d --rm --init \
    --network "container:$app_cid" \
    --cap-drop ALL \
    --security-opt no-new-privileges \
    --label "dev-container.expose-sid=$sid" \
    --label "dev-container.expose-session=$session_id" \
    "$helper_image" sleep infinity 2>/dev/null) || helper_cid=""

  cleanup_expose_session() {
    if [[ -n "${helper_cid:-}" ]]; then
      docker rm -f "$helper_cid" >/dev/null 2>&1 || true
    else
      local sess_cids
      sess_cids=$(docker ps -aq --filter "label=dev-container.expose-session=$session_id" 2>/dev/null || true)
      if [[ -n "$sess_cids" ]]; then
        # shellcheck disable=SC2086
        docker rm -f $sess_cids >/dev/null 2>&1 || true
      fi
    fi
  }
  trap cleanup_expose_session RETURN

  local py_script
  IFS= read -r -d '' py_script <<'PYEOF' || true
import os
import selectors
import signal
import socket
import subprocess
import sys
import threading

bridge_port = int(sys.argv[1])
helper_cid = sys.argv[2]
target_host = sys.argv[3]
target_port = int(sys.argv[4])

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", bridge_port))
srv.listen(16)
srv.setblocking(False)

def handle_client(conn):
    if not helper_cid:
        conn.close()
        return
    proc = subprocess.Popen(
        [
            "docker", "exec", "-i", helper_cid,
            "python3", "-c",
            (
                "import os,selectors,socket,sys\n"
                "s=socket.create_connection((sys.argv[1],int(sys.argv[2])))\n"
                "sel=selectors.DefaultSelector()\n"
                "sel.register(0,selectors.EVENT_READ)\n"
                "sel.register(s,selectors.EVENT_READ)\n"
                "while True:\n"
                "  for k,_ in sel.select():\n"
                "    if k.fd==0:\n"
                "      d=os.read(0,65536)\n"
                "      if not d:\n"
                "        sel.unregister(0)\n"
                "        try:\n"
                "          s.shutdown(socket.SHUT_WR)\n"
                "        except OSError:\n"
                "          pass\n"
                "        continue\n"
                "      try:\n"
                "        s.sendall(d)\n"
                "      except OSError:\n"
                "        raise SystemExit(0)\n"
                "    else:\n"
                "      try:\n"
                "        d=s.recv(65536)\n"
                "      except OSError:\n"
                "        raise SystemExit(0)\n"
                "      if not d: raise SystemExit(0)\n"
                "      try:\n"
                "        while d:\n"
                "          n=os.write(1,d)\n"
                "          d=d[n:]\n"
                "      except OSError:\n"
                "        raise SystemExit(0)\n"
            ),
            target_host,
            str(target_port),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    in_fd = proc.stdin.fileno()
    out_fd = proc.stdout.fileno()
    def write_all_fd(fd, data):
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]
    def sock_to_proc():
        try:
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                write_all_fd(in_fd, data)
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
    def proc_to_sock():
        try:
            while True:
                data = os.read(out_fd, 65536)
                if not data:
                    break
                conn.sendall(data)
        except OSError:
            pass
        finally:
            try:
                conn.shutdown(socket.SHUT_WR)
            except OSError:
                pass
    t1 = threading.Thread(target=sock_to_proc, daemon=True)
    t2 = threading.Thread(target=proc_to_sock, daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    try:
        conn.close()
    except OSError:
        pass
    proc.terminate()
    proc.wait()

sel = selectors.DefaultSelector()
sel.register(srv, selectors.EVENT_READ)
stdin_fd = sys.stdin.fileno()
r_pipe, w_pipe = os.pipe()
sel.register(r_pipe, selectors.EVENT_READ)

def watch_stdin():
    while True:
        try:
            chunk = os.read(stdin_fd, 4096)
        except OSError:
            chunk = b""
        if not chunk:
            try:
                os.write(w_pipe, b"x")
            except OSError:
                pass
            break

def notify_stop(*_args):
    try:
        os.write(w_pipe, b"x")
    except OSError:
        pass

signal.signal(signal.SIGTERM, notify_stop)
signal.signal(signal.SIGINT, notify_stop)
threading.Thread(target=watch_stdin, daemon=True).start()

try:
    while True:
        for key, _ in sel.select():
            if key.fd == r_pipe:
                raise SystemExit(0)
            conn, _ = srv.accept()
            conn.setblocking(True)
            threading.Thread(target=handle_client, args=(conn,), daemon=True).start()
finally:
    srv.close()
    for fd in (r_pipe, w_pipe):
        try:
            os.close(fd)
        except OSError:
            pass
PYEOF
  python3 -c "$py_script" "$bridge_port" "$helper_cid" "$target_host" "$target_port"
}
