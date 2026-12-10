# shellcheck shell=bash disable=SC2034,SC2154

slot_name_of() {
  local base; base=$(basename "$1")
  base=${base%-workspace}
  if [[ "$base" =~ ^0-(slot-[0-9]+)-.+ ]]; then
    echo "${BASH_REMATCH[1]}"
    return 0
  fi
  if [[ "$base" == "0-"*"-${SLOT_PROJECT_PREFIX}" ]]; then
    base=${base#0-}
    echo "${base%-"${SLOT_PROJECT_PREFIX}"}"
    return 0
  fi
  echo "${base#"${SLOT_PROJECT_PREFIX}"-}"
}

_sid_exists() {
  local sid="$1"
  [[ -f "$STATE/leases/${sid}.json" || -f "$STATE/parked/${sid}.json" || -f "$STATE/ports/${sid}.ports" || -f "$STATE/env/${sid}.env" ]] && return 0
  command -v docker >/dev/null 2>&1 && docker volume inspect "${sid}-workspace" >/dev/null 2>&1 && return 0
  return 1
}

slot_id_of() {
  local base; base=$(basename "$1")
  base=${base%-workspace}
  case "$base" in
    0-slot-[0-9]*-*|"0-"*"-${SLOT_PROJECT_PREFIX}"|"${SLOT_PROJECT_PREFIX}-"*) echo "$base"; return 0 ;;
  esac
  local new_sid="0-${base}-${SLOT_PROJECT_PREFIX}"
  local legacy_sid="${SLOT_PROJECT_PREFIX}-${base}"
  if _sid_exists "$new_sid"; then
    echo "$new_sid"
  elif _sid_exists "$legacy_sid"; then
    echo "$legacy_sid"
  else
    echo "$new_sid"
  fi
}

slot_is_ours() {
  local target="$1"
  if [[ "$target" == /* && -d "$target" ]]; then
    [[ -d "$target/.git" ]] || return 1
    local o; o=$(git -C "$target" remote get-url origin 2>/dev/null) || return 1
    [[ "$o" == "$origin_url" ]]
    return
  fi
  local sid; sid=$(slot_id_of "$target")
  local spec v
  spec=$(spec_of "$sid")
  case "$spec" in
    vol:*)
      v=${spec#vol:}
      local o p
      o=$(docker volume inspect "$v" --format '{{index .Labels "dev-container.origin"}}' 2>/dev/null || true)
      p=$(docker volume inspect "$v" --format '{{index .Labels "dev-container.project"}}' 2>/dev/null || true)
      if [[ -n "$p" ]]; then
        [[ "$p" == "$SLOT_PROJECT_PREFIX" ]] || return 1
        [[ -z "$origin_url" || "$o" == "$origin_url" ]]
      else
        sid_is_this_projects "$sid"
      fi
      ;;
    dir:*)
      local dir="${spec#dir:}"
      [[ -d "$dir/.git" ]] || return 1
      local o; o=$(git -C "$dir" remote get-url origin 2>/dev/null) || return 1
      [[ "$o" == "$origin_url" ]]
      ;;
    *)
      local vol; vol=$(slot_volume_of "$sid")
      if docker volume inspect "$vol" >/dev/null 2>&1; then
        local o p
        o=$(docker volume inspect "$vol" --format '{{index .Labels "dev-container.origin"}}' 2>/dev/null || true)
        p=$(docker volume inspect "$vol" --format '{{index .Labels "dev-container.project"}}' 2>/dev/null || true)
        [[ "$p" == "$SLOT_PROJECT_PREFIX" ]] || return 1
        [[ -z "$origin_url" || "$o" == "$origin_url" ]]
        return
      fi
      return 1
      ;;
  esac
}

# Whether SID is one of this project's own slots. The label prefix alone cannot
# say: a project "demo" matches "demo-*", and so does the slot "demo-bar-slot-1"
# of another project labelled "demo-bar". So after the prefix, the root decides:
#   1. the lease records repo_root: it must be this project's root;
#   2. no lease or none recorded: the slot volume's repo-root label, if any;
#   3. neither (a lease from before repo_root, a reservation, a compose project
#      with nothing left): the name must have the shape this engine gives its own
#      slots, "<label>-slot-*". That never claims "demo-bar-slot-1" for "demo", at
#      the price of skipping a hand-named legacy slot - skipped, never touched.
sid_is_this_projects() {
  local sid="$1" root="" mine theirs is_new=0
  if [[ "$sid" =~ ^0-slot-[0-9]+-"${SLOT_PROJECT_PREFIX}"$ ]]; then
    is_new=1
  elif [[ "$sid" == "0-"*"-${SLOT_PROJECT_PREFIX}" ]]; then
    :
  else
    case "$sid" in "${SLOT_PROJECT_PREFIX}-"*) ;; *) return 1 ;; esac
  fi
  root=$(lease_field "$(lease_file_of "$sid")" repo_root 2>/dev/null) || root=""
  if [[ -z "$root" ]]; then
    root=$(docker volume inspect "$(slot_volume_of "$sid")" --format '{{index .Labels "dev-container.repo-root"}}' 2>/dev/null || true)
  fi
  if [[ -n "$root" ]]; then
    mine=$(project_canonical_root "$repo_root")
    theirs=$(project_canonical_root "$root")
    [[ "$mine" == "$theirs" ]]
    return
  fi
  (( is_new )) && return 0
  [[ "${sid#"${SLOT_PROJECT_PREFIX}"-}" == slot-* ]]
}

foreign_slot_exists() {
  local name="$1" v proj_lbl
  while IFS= read -r v; do
    [[ -n "$v" ]] || continue
    proj_lbl=$(docker volume inspect "$v" --format '{{index .Labels "dev-container.project"}}' 2>/dev/null || true)
    if [[ -n "$proj_lbl" && "$proj_lbl" != "$SLOT_PROJECT_PREFIX" ]]; then
      return 0
    fi
  done < <(docker volume ls --format '{{.Name}}' 2>/dev/null | grep -E -- "(^0-${name}-.+|-${name})-workspace$" || true)
  return 1
}

our_slot_ids() {
  local -a vfilters=("--filter" "label=dev-container.project=$SLOT_PROJECT_PREFIX")
  if [[ -n "${origin_url:-}" ]]; then
    vfilters+=("--filter" "label=dev-container.origin=$origin_url")
  fi
  {
    docker volume ls "${vfilters[@]}" --format '{{.Name}}' 2>/dev/null \
      | sed -n 's/-workspace$//p'
    if [[ -n "${slots_dir:-}" && -d "$slots_dir" ]]; then
      local d sid
      for d in "$slots_dir"/*/; do
        [[ -d "$d" ]] || continue
        sid=$(slot_id_of "${d%/}")
        if slot_is_ours "$sid"; then echo "$sid"; fi
      done
    fi
    if [[ -d "${STATE:-}/leases" ]]; then
      local lf sid
      for lf in "$STATE/leases"/*.json; do
        [[ -f "$lf" ]] || continue
        sid=$(basename "$lf" .json)
        if slot_exists "$sid" && slot_is_ours "$sid"; then echo "$sid"; fi
      done
    fi
  } | sort -u
}

slot_dir_is_leased() {
  local dir="$1" slot_dir="$1"
  case "$dir" in
    */docs/repo) slot_dir="${dir%/docs/repo}" ;;
  esac
  slot_is_ours "$slot_dir" 2>/dev/null || return 1
  local sid; sid=$(slot_id_of "$slot_dir")
  [[ -f "$(lease_file_of "$sid")" ]]
}

slot_looks_complete() {
  local dir="$1"
  local sid="${2:-$(slot_id_of "$dir")}"
  [[ -s "$(slot_ports_file "$sid")" ]] || return 1
  [[ -f "$(slot_env_file_of "$sid")" || ( -n "$dir" && -f "$dir/$COMPOSE_DIR/.env" ) ]] || return 1
  if [[ -n "$dir" && -d "$dir" && -n "${SLOT_REPOS_CATALOG:-}" ]]; then
    local path
    while IFS= read -r path; do
      [[ -n "$path" ]] || continue
      [[ -e "$dir/$path/.git" ]] || return 1
    done < <(printf '%s' "$SLOT_REPOS_CATALOG" | jq -r '.repos[] | select(.attach == "default") | .path')
  fi
  return 0
}

slot_unbuilt_reason() {
  local dir="$1"
  local sid="${2:-$(slot_id_of "$dir")}"
  slot_looks_complete "$dir" "$sid" && return 1
  local missing=""
  if [[ -n "$dir" && -d "$dir" && -n "${SLOT_REPOS_CATALOG:-}" ]]; then
    local path
    while IFS= read -r path; do
      [[ -n "$path" ]] || continue
      if [[ ! -e "$dir/$path/.git" ]]; then
        missing="${missing:+$missing, }$path (the repository clone is missing)"
      fi
    done < <(printf '%s' "$SLOT_REPOS_CATALOG" | jq -r '.repos[] | select(.attach == "default") | .path')
  fi
  [[ -s "$(slot_ports_file "$sid")" ]] || missing="${missing:+$missing, }recorded ports"
  [[ -f "$(slot_env_file_of "$sid")" || ( -n "$dir" && -f "$dir/$COMPOSE_DIR/.env" ) ]] \
    || missing="${missing:+$missing, }its env file ($(slot_env_file_of "$sid"))"
  echo "its creation never finished — missing $missing. Remove it with 'down $(slot_name_of "$sid") --force' and acquire again."
}

slot_catalog_repos_iter() {
  local target="${1:-}" seen_paths=" "
  local cat="${SLOT_REPOS_CATALOG:-}"
  if [[ -n "$cat" ]] && [[ "$(printf '%s' "$cat" | jq -r '.repos | length' 2>/dev/null || echo 0)" -gt 0 ]]; then
    local alias path url mode legacy_docs slug is_ro colprefix
    while IFS=$'\037' read -r alias path url mode legacy_docs; do
      [[ -n "$alias" ]] || continue
      seen_paths+="$path "
      slug=$(repo_github_slug "$url")
      if [[ -z "$slug" && "$legacy_docs" == "1" && "$url" == /* ]]; then
        slug="${docs_gh_repo:-}"
      fi
      [[ "$mode" == "ro" ]] && is_ro=1 || is_ro=0
      case "$alias" in
        docs) colprefix="docs" ;;
        docs-fix) colprefix="docsfix" ;;
        *) colprefix="$alias" ;;
      esac
      printf '%s\037%s\037%s\037%s\037%s\037%s\n' "$path" "$path" "$colprefix" "$url" "$slug" "$is_ro"
    done < <(printf '%s' "$cat" | jq -r '.repos[] | [.alias, .path, .url, .mode, (if .legacy_docs then "1" else "0" end)] | join("\u001f")')
  else
    seen_paths+="docs/repo docs/fix "
    printf '%s\037%s\037%s\037%s\037%s\037%s\n' "docs/repo" "docs/repo" "docs" "${DOCS_REPO_URL:-}" "${docs_gh_repo:-}" "1"
    printf '%s\037%s\037%s\037%s\037%s\037%s\n' "docs/fix" "docs/fix" "docsfix" "${DOCS_REPO_URL:-}" "${docs_gh_repo:-}" "0"
  fi
  if [[ -n "$target" ]]; then
    local sid state_file
    if [[ "$target" == /* ]]; then
      sid=$(slot_id_of "$target" 2>/dev/null || true)
    else
      sid="$target"
    fi
    if [[ -n "$sid" ]]; then
      state_file=$(slot_repos_state_file_of "$sid")
      if [[ -f "$state_file" ]]; then
        local alias path slug mode is_ro colprefix
        while IFS=$'\037' read -r alias path slug mode; do
          [[ -n "$path" ]] || continue
          case "$seen_paths" in *" $path "*) continue ;; esac
          seen_paths+="$path "
          [[ "$mode" == "ro" ]] && is_ro=1 || is_ro=0
          case "$alias" in
            docs) colprefix="docs" ;;
            docs-fix) colprefix="docsfix" ;;
            *) colprefix="$alias" ;;
          esac
          printf '%s\037%s\037%s\037%s\037%s\037%s\n' "$path" "$path" "$colprefix" "" "$slug" "$is_ro"
        done < <(jq -r '.[]? | [.alias, .path, (.slug // ""), (.mode // "rw")] | join("\u001f")' "$state_file" 2>/dev/null || true)
      fi
    fi
  fi
}

slot_repos_union_tsv() {
  local target="${1:-}" seen_paths=" "
  local cat="${SLOT_REPOS_CATALOG:-}"
  if [[ -n "$cat" ]] && [[ "$(printf '%s' "$cat" | jq -r '.repos | length' 2>/dev/null || echo 0)" -gt 0 ]]; then
    local alias path url mode attach rbranch pin_file auth rw_alias legacy_docs slug
    while IFS=$'\037' read -r alias path url mode attach rbranch pin_file auth rw_alias legacy_docs; do
      [[ -n "$alias" ]] || continue
      seen_paths+="$path "
      slug=$(repo_github_slug "$url")
      if [[ -z "$slug" && "$legacy_docs" == "1" && "$url" == /* ]]; then
        slug="${docs_gh_repo:-}"
      fi
      printf '%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\n' \
        "$alias" "$path" "$url" "$slug" "$mode" "$attach" "$rbranch" "$pin_file" "$auth" "$rw_alias" "$legacy_docs"
    done < <(printf '%s' "$cat" | jq -r '.repos[] | [.alias, .path, (.url // ""), (.mode // "rw"), (.attach // "default"), (.branch // ""), (.pin_file // ""), (.auth // "project"), (.rw_alias // ""), (if .legacy_docs then "1" else "0" end)] | join("\u001f")')
  fi
  if [[ -n "$target" ]]; then
    local sid state_file
    if [[ "$target" == /* ]]; then
      sid=$(slot_id_of "$target" 2>/dev/null || true)
    else
      sid="$target"
    fi
    if [[ -n "$sid" ]]; then
      state_file=$(slot_repos_state_file_of "$sid")
      if [[ -f "$state_file" ]]; then
        local alias path slug mode attach
        while IFS=$'\037' read -r alias path slug mode attach; do
          [[ -n "$path" ]] || continue
          case "$seen_paths" in *" $path "*) continue ;; esac
          seen_paths+="$path "
          printf '%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\n' \
            "$alias" "$path" "" "$slug" "$mode" "$attach" "" "" "project" "" "0"
        done < <(jq -r '.[]? | [.alias, .path, (.slug // ""), (.mode // "rw"), (.attach // "optional")] | join("\u001f")' "$state_file" 2>/dev/null || true)
      fi
    fi
  fi
  case "$seen_paths" in
    *" docs/repo "*) ;;
    *)
      seen_paths+="docs/repo "
      printf '%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\n' \
        "docs" "docs/repo" "${DOCS_REPO_URL:-}" "${docs_gh_repo:-}" "ro" "default" "" "${DOCS_PIN_FILE:-.github/docs-pin}" "project" "docs-fix" "1"
      ;;
  esac
  case "$seen_paths" in
    *" docs/fix "*) ;;
    *)
      printf '%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\037%s\n' \
        "docs-fix" "docs/fix" "${DOCS_REPO_URL:-}" "${docs_gh_repo:-}" "rw" "optional" "" "" "project" "" "1"
      ;;
  esac
}

slot_is_clean_for_reuse() {
  local dir="$1"
  local _path _lbl _col _url _slug _ro
  if target_is_facts "$dir"; then
    facts_of "$dir" >/dev/null
    if facts_norepo "$dir"; then
      while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
        docs_repo_is_clean "$dir" "$_path" "$_lbl" "$_col" "$_url" "$_slug" "$_ro" || return 1
      done < <(slot_catalog_repos_iter "$dir")
      return 0
    fi
    ! facts_unreadable "$dir" || return 1
    [[ -z "$(facts_lines "$dir" status)" ]] || return 1
    [[ -z "$(facts_lines "$dir" stash)" ]] || return 1
    while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
      docs_repo_is_clean "$dir" "$_path" "$_lbl" "$_col" "$_url" "$_slug" "$_ro" || return 1
    done < <(slot_catalog_repos_iter "$dir")
    head_is_delivered "$dir"
    return
  fi
  [[ -d "$dir" ]] || return 1
  if [[ ! -e "$dir/.git" ]]; then
    while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
      docs_repo_is_clean "$dir" "$_path" "$_lbl" "$_col" "$_url" "$_slug" "$_ro" || return 1
    done < <(slot_catalog_repos_iter "$dir")
    return 0
  fi
  git -C "$dir" rev-parse --git-dir >/dev/null 2>&1 || return 1
  [[ -z "$(git -C "$dir" status --porcelain 2>/dev/null)" ]] || return 1
  [[ -z "$(git -C "$dir" stash list 2>/dev/null)" ]] || return 1
  while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
    docs_repo_is_clean "$dir" "$_path" "$_lbl" "$_col" "$_url" "$_slug" "$_ro" || return 1
  done < <(slot_catalog_repos_iter "$dir")
  head_is_delivered "$dir"
}

slot_is_clean_for_teardown() {
  local dir="$1"
  slot_is_clean_for_reuse "$dir" || return 1
  slot_worktrees_of "$dir"
  (( ${#WORKTREES[@]} == 0 )) || return 1
  collect_branch_statuses "$dir"
  (( HELD_COUNT == 0 && UNKNOWN_COUNT == 0 ))
}

slot_dirty_column() {
  local dir="$1" out="" n status_out="" stash_out=""
  local is_facts=0 has_repo=1
  if target_is_facts "$dir"; then
    is_facts=1
    facts_of "$dir" >/dev/null
    if facts_norepo "$dir"; then
      has_repo=0
    elif facts_unreadable "$dir"; then
      echo "unreadable"
      return 0
    else
      status_out=$(facts_lines "$dir" status)
      stash_out=$(facts_lines "$dir" stash)
    fi
  else
    if [[ ! -d "$dir" ]]; then
      echo "unreadable"
      return 0
    elif [[ ! -e "$dir/.git" ]]; then
      has_repo=0
    elif ! git -C "$dir" rev-parse --git-dir >/dev/null 2>&1; then
      echo "unreadable"
      return 0
    else
      status_out=$(git -C "$dir" status --porcelain 2>/dev/null)
      stash_out=$(git -C "$dir" stash list 2>/dev/null)
    fi
  fi
  n=$(printf '%s' "$status_out" | grep -c . || true)
  (( n > 0 )) && out="uncommitted:$n"
  n=$(printf '%s' "$stash_out" | grep -c . || true)
  (( n > 0 )) && out="${out:+$out,}stash:$n"

  local -a all_prunable=()
  local _path _lbl _col _url _slug _ro
  while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
    docs_repo_is_clean "$dir" "$_path" "$_lbl" "$_col" "$_url" "$_slug" "$_ro" || out="${out:+$out,}$DOCS_DIRTY_COLUMN"
    (( ${#DOCS_PRUNABLE_BRANCHES[@]} == 0 )) || all_prunable+=("${DOCS_PRUNABLE_BRANCHES[@]}")
  done < <(slot_catalog_repos_iter "$dir")
  DOCS_PRUNABLE_BRANCHES=(${all_prunable[@]+"${all_prunable[@]}"})

  if (( has_repo )); then
    local head_branch head_held=0
    head_branch=$(head_branch_of "$dir")
    if head_is_delivered "$dir"; then
      head_held=0
    else
      head_held=1
    fi
    (( head_held )) && out="${out:+$out,}head:held"

    collect_branch_statuses "$dir"
    local held=$((HELD_COUNT + UNKNOWN_COUNT))
    [[ -n "$head_branch" ]] && (( head_held )) && held=$((held - 1))
    (( held > 0 )) && out="${out:+$out,}held:$held branches"

    slot_worktrees_of "$dir"
    (( ${#WORKTREES[@]} > 0 )) && out="${out:+$out,}worktrees:${#WORKTREES[@]}"
  else
    PRUNABLE_BRANCHES=()
  fi

  [[ -n "$out" ]] || out="clean"
  local prunable=$(( ${#PRUNABLE_BRANCHES[@]} + ${#DOCS_PRUNABLE_BRANCHES[@]} ))
  if (( prunable > 0 )); then
    if (( is_facts )); then
      if [[ ! -f "$(lease_file_of "$dir")" && ! -f "$(parked_file_of "$dir")" ]]; then
        out+=",prunable:$prunable"
      fi
    elif ! slot_dir_is_leased "$dir" \
       && [[ ! -f "$(parked_file_of "$(slot_id_of "$dir")")" ]]; then
      out+=",prunable:$prunable"
    fi
  fi
  echo "$out"
}

slot_dirty_report() {
  local dir="$1" out="" v has_repo=1
  if target_is_facts "$dir"; then
    facts_of "$dir" >/dev/null
    if facts_norepo "$dir"; then
      has_repo=0
    elif facts_unreadable "$dir"; then
      printf '  unreadable: could not read repository facts from %s\n' "$dir"
      return 0
    else
      v=$(facts_lines "$dir" status)
      [[ -z "$v" ]] || out+="  uncommitted:"$'\n'"$(printf '%s\n' "$v" | sed 's/^/    /')"$'\n'
      v=$(facts_lines "$dir" stash)
      [[ -z "$v" ]] || out+="  stashed:"$'\n'"$(printf '%s\n' "$v" | sed 's/^/    /')"$'\n'
    fi
  else
    if [[ ! -d "$dir" ]]; then
      printf '  unreadable: slot directory does not exist at %s\n' "$dir"
      return 0
    elif [[ ! -e "$dir/.git" ]]; then
      has_repo=0
    elif ! git -C "$dir" rev-parse --git-dir >/dev/null 2>&1; then
      printf '  unreadable: could not read git repository at %s\n' "$dir"
      return 0
    else
      v=$(git -C "$dir" status --porcelain 2>/dev/null)
      [[ -z "$v" ]] || out+="  uncommitted:"$'\n'"$(printf '%s\n' "$v" | sed 's/^/    /')"$'\n'
      v=$(git -C "$dir" stash list 2>/dev/null)
      [[ -z "$v" ]] || out+="  stashed:"$'\n'"$(printf '%s\n' "$v" | sed 's/^/    /')"$'\n'
    fi
  fi
  local _path _lbl _col _url _slug _ro _rep_lbl
  while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
    _rep_lbl="$_col"
    [[ "$_col" == docs || "$_col" == docsfix ]] && _rep_lbl="$_lbl"
    docs_repo_is_clean "$dir" "$_path" "$_rep_lbl" "$_col" "$_url" "$_slug" "$_ro" || out+="  $DOCS_DIRTY_REASON"$'\n'
  done < <(slot_catalog_repos_iter "$dir")
  if (( has_repo )); then
    if [[ -z "$(head_branch_of "$dir")" ]] && ! head_is_delivered "$dir"; then
      local tip
      if target_is_facts "$dir"; then
        tip=$(fact "$dir" head | cut -f2)
        tip=${tip:0:7}
      else
        tip=$(git -C "$dir" rev-parse --short HEAD 2>/dev/null)
      fi
      out+="  detached HEAD at $tip, not reachable from any remote ref"$'\n'
    fi
    collect_branch_statuses "$dir"
    if (( ${#BRANCH_REPORTS[@]} > 0 )); then
      out+="  held/unknown branches:"$'\n'
      local r
      for r in "${BRANCH_REPORTS[@]}"; do out+="    $r"$'\n'; done
    fi
    slot_worktrees_of "$dir"
    if (( ${#WORKTREES[@]} > 0 )); then
      out+="  worktrees — a session may be working in one right now:"$'\n'
      local w
      for w in "${WORKTREES[@]}"; do out+="    $w"$'\n'; done
    fi
  fi
  printf '%s' "$out"
}

reset_slot() {
  local dir="$1"
  shift || true
  local -a keep_aliases=("$@")
  local sid branch
  sid=$(slot_id_of "$dir")
  branch=$(default_branch "$dir")
  echo "▸ resetting $dir to origin/$branch"
  apply_checkout_check_stat "$dir"
  forge_git -C "$dir" fetch --quiet origin || { echo "  ! could not fetch origin - resetting to the last fetched origin/$branch" >&2; forge_hint_for "$dir"; }
  git -C "$dir" checkout --quiet "$branch" --
  git -C "$dir" reset --quiet --hard "origin/$branch"
  local excl_p
  while IFS= read -r excl_p; do
    [[ -n "$excl_p" ]] || continue
    ensure_excluded "$dir" "/$excl_p"
  done < <(slot_repos_all_present_paths "$sid" "${SLOT_REPOS_CATALOG:-}")
  if ! git -C "$dir" clean -fd --quiet; then
    echo "  ! git clean -fd left path(s) behind in $dir — see 'git -C $dir clean -n -d'" >&2
  fi

  local -a dropped_aliases=()
  local alias path url slug mode attach rbranch pin_file auth rw_alias legacy_docs
  local colprefix rep_lbl is_ro keep ka sub_branch
  while IFS=$'\037' read -r alias path url slug mode attach rbranch pin_file auth rw_alias legacy_docs; do
    [[ -n "$path" ]] || continue
    [[ -f "$dir/$path/.git/HEAD" || -f "$dir/$path/.git" ]] || continue
    [[ "$mode" == "ro" ]] && is_ro=1 || is_ro=0
    colprefix="$alias"
    rep_lbl="$alias"
    if [[ "$legacy_docs" == "1" ]]; then
      [[ "$alias" == "docs" ]] && { colprefix="docs"; rep_lbl="docs/repo"; }
      [[ "$alias" == "docs-fix" ]] && { colprefix="docsfix"; rep_lbl="docs/fix"; }
    fi
    if ! docs_repo_is_clean "$dir" "$path" "$rep_lbl" "$colprefix" "$url" "$slug" "$is_ro"; then
      echo "⚠ '$sid': skipping dirty sub-repo '$alias' ($path) during reset — $DOCS_DIRTY_REASON" >&2
      continue
    fi
    keep=0
    for ka in ${keep_aliases[@]+"${keep_aliases[@]}"}; do
      [[ "$ka" == "$alias" ]] && { keep=1; break; }
    done
    if [[ "$attach" == "optional" ]] && (( ! keep )); then
      rm -rf -- "$dir/$path"
      dropped_aliases+=("$alias")
      continue
    fi
    if [[ "$mode" == "rw" ]]; then
      forge_git -C "$dir/$path" fetch --quiet origin || true
      sub_branch="$rbranch"
      [[ -n "$sub_branch" ]] || sub_branch=$(default_branch "$dir/$path")
      if git -C "$dir/$path" show-ref --verify --quiet "refs/heads/$sub_branch"; then
        git -C "$dir/$path" checkout --quiet "$sub_branch" --
      else
        git -C "$dir/$path" checkout --quiet -B "$sub_branch" "origin/$sub_branch"
      fi
      git -C "$dir/$path" reset --quiet --hard "origin/$sub_branch"
      git -C "$dir/$path" clean -fd --quiet || true
    else
      if [[ -n "$pin_file" ]]; then
        sync_repo_to_pin "$dir" "$path" "$pin_file" "$auth" \
          || echo "  ! could not fetch pin into $path — anything that reads $path will say so" >&2
      fi
      guard_repo_readonly "$dir" "$path" "$alias" "$rw_alias" "$legacy_docs"
    fi
  done < <(slot_repos_union_tsv "$sid")

  if (( ${#dropped_aliases[@]} > 0 )); then
    local state_file; state_file=$(slot_repos_state_file_of "$sid")
    if [[ -f "$state_file" || -f "$(lease_file_of "$sid")" ]]; then
      local drop_json cur_state new_state
      drop_json=$(jq -nc '$ARGS.positional' --args "${dropped_aliases[@]}")
      cur_state=$(slot_repos_read_state "$sid")
      new_state=$(printf '%s' "$cur_state" | jq -c --argjson drop "$drop_json" '[.[] | select(.alias as $a | ($drop | index($a)) == null)]')
      [[ ! -f "$state_file" ]] || slot_repos_write_state "$sid" "$new_state"
      slot_repos_sync_lease "$sid" "$new_state"
    fi
  fi

  apply_checkout_git_identity "$dir"
  local sha url
  sha=$(git -C "$dir" rev-parse --short HEAD)
  url=$(git -C "$dir" remote get-url origin)
  echo "▸ reset to $sha from $url (origin/$branch)"
}

slot_dir_established() {
  local p="$1" name parent root
  SLOT_REAL_DIR=""
  if [[ -z "$p" ]]; then
    echo "refusing to remove an empty path." >&2
    return 1
  fi
  if [[ "$p" != /* ]]; then
    echo "refusing to remove '$p': not an absolute path." >&2
    return 1
  fi
  case "/$p/" in
    */../*|*/./*)
      echo "refusing to remove '$p': it has a '.' or '..' component." >&2
      return 1 ;;
  esac
  while [[ "$p" == */ && "$p" != / ]]; do p=${p%/}; done
  if [[ "$p" == / ]]; then
    echo "refusing to remove '/'." >&2
    return 1
  fi
  if [[ -L "$p" ]]; then
    echo "refusing to remove '$p': it is a symlink." >&2
    return 1
  fi
  if [[ ! -d "$p" ]]; then
    echo "refusing to remove '$p': not a directory." >&2
    return 1
  fi
  name=$(basename "$p")
  if ! parent=$(cd -P "$(dirname "$p")" 2>/dev/null && pwd -P); then
    echo "refusing to remove '$p': its parent cannot be resolved." >&2
    return 1
  fi
  local root=""
  [[ -d "$slots_dir" ]] && root=$(cd -P "$slots_dir" 2>/dev/null && pwd -P)
  local stub_root=""
  [[ -n "${DOCKER_STUB_STATE:-}" && -d "$DOCKER_STUB_STATE/volumes" ]] && stub_root=$(cd -P "$DOCKER_STUB_STATE/volumes" 2>/dev/null && pwd -P)
  if [[ ( -z "$root" || "$parent" != "$root" ) && ( -z "$stub_root" || "$parent" != "$stub_root" ) ]]; then
    echo "refusing to remove '$p': it is not a direct child of the slots root." >&2
    return 1
  fi
  p="$parent/$name"
  if [[ -f "$(holder_file_of "$p")" && ! -e "$p/.git" && ! -L "$p/.git" ]]; then
    :
  elif ! slot_is_ours "$p"; then
    echo "refusing to remove '$p': it is neither marked as a slot nor a checkout of this project." >&2
    return 1
  fi
  SLOT_REAL_DIR="$p"
}

slot_index_of() {
  local base; base=$(slot_name_of "$1")
  [[ "$base" =~ ^slot-([0-9]+)$ ]] || return 1
  echo "${BASH_REMATCH[1]}"
}

# A number belongs to any slot of any project (live, expired, reserved, parked,
# ported, volume-backed, or port-active), so two projects never share a slot
# number or its port block.
pool_number_taken() {
  local n="$1" f
  for f in \
    "$STATE/leases/0-slot-$n-"*.json "$STATE/leases/"*-"slot-$n.json" \
    "$STATE/parked/0-slot-$n-"*.json "$STATE/parked/"*-"slot-$n.json" \
    "$STATE/ports/0-slot-$n-"*.ports "$STATE/ports/"*-"slot-$n.ports"; do
    [[ -f "$f" ]] && return 0
  done
  if command -v docker >/dev/null 2>&1; then
    if [[ -n "$(docker volume ls --filter "label=dev-container.slot-num=$n" --format '{{.Name}}' 2>/dev/null)" ]]; then
      return 0
    fi
    if docker volume ls --format '{{.Name}}' 2>/dev/null | grep -Eq "^(0-slot-${n}-.+-workspace|.*-slot-${n}-workspace)$"; then
      return 0
    fi
  fi
  pool_block_in_use "$n" && return 0
  return 1
}

# A slot idle past the limit has no live lease but its containers may still be
# up, publishing the ports of its number.
pool_block_in_use() {
  local number="$1" index=0 name
  for name in $SLOT_PORT_NAMES; do
    port_in_use $(( SLOT_PORT_BASE + number * SLOT_PORT_BLOCK + index )) && return 0
    index=$((index + 1))
  done
  return 1
}

default_slot_name() {
  local limit=$SLOT_INDEX_CEILING i sid
  for (( i = 1; i <= limit; i++ )); do
    ! slot_block_has_forbidden_port "$i" || continue
    [[ -z "${slots_dir:-}" || ! -e "$slots_dir/slot-$i" ]] || continue
    sid=$(slot_id_of "slot-$i")
    ! docker volume inspect "$(slot_volume_of "$sid")" >/dev/null 2>&1 || continue
    ! pool_number_taken "$i" || continue
    ! pool_block_in_use "$i" || continue
    echo "slot-$i"; return
  done
  die "no free default name — slot-1..slot-$limit are all taken."
}

create_slot() {
  local name="$1"
  local proj; proj=$(slot_id_of "$name")
  local vol; vol=$(slot_volume_of "$proj")

  if docker volume inspect "$vol" >/dev/null 2>&1; then
    die "slot volume already exists: $vol"
  fi
  if [[ -n "${slots_dir:-}" && -e "$slots_dir/$name" ]]; then
    die "slot dir already exists: $slots_dir/$name"
  fi

  local catalog="${SLOT_REPOS_CATALOG:-$(slot_repos_catalog_json)}"
  slot_repos_check_untracked "$repo_root" "$catalog"
  local selected_repos="${ACQUIRE_SELECTED_REPOS_JSON:-}"
  if [[ -z "$selected_repos" ]]; then
    selected_repos=$(slot_repos_select_for_acquire "$catalog" 0)
  fi
  local excludes_nl excludes_sp
  excludes_nl=$(slot_repos_paths_nl "$catalog")
  excludes_sp=$(printf '%s' "$excludes_nl" | tr '\n' ' ')

  local slot_num; slot_num=$(slot_index_of "$name" 2>/dev/null || true)
  echo "▸ creating workspace volume $vol"
  local -a vol_labels=(
    --label "dev-container.sid=$proj"
    --label "dev-container.project=$SLOT_PROJECT_PREFIX"
    --label "dev-container.origin=$origin_url"
    --label "dev-container.repo-root=$repo_root"
  )
  [[ -z "$slot_num" ]] || vol_labels+=(--label "dev-container.slot-num=$slot_num")
  docker volume create "${vol_labels[@]}" "$vol" >/dev/null || die "creating the volume $vol failed — the reason is above this line."
  spec_reset "$proj"

  rm -f "$(slot_env_file_of "$proj")" "$(slot_overlay_of "$proj")"
  ensure_slot_env "$proj"

  local svc
  svc=$(container_service_of "" "$proj") || exit 1

  echo "▸ cloning the main checkout into $vol"
  local engine_image="${DEV_CONTAINER_ENGINE_IMAGE:-dev-container-engine:local}"
  local clone_owner="${CONTAINER_UID:-1000}:${CONTAINER_GID:-1000}"
  local stage
  stage=$(mktemp -d) || die "could not create staging directory for '$proj'."
  if [[ -d "$repo_root/.git" ]]; then
    tar -C "$repo_root" -cf - .git | tar -C "$stage" -xpf - \
      || { rm -rf "$stage"; die "staging git history for '$proj' failed — the reason is above this line."; }
  elif [[ -f "$repo_root/.git" ]]; then
    git clone --quiet --no-hardlinks --no-checkout "$repo_root" "$stage/.dev-container-clone" \
      && mv "$stage/.dev-container-clone/.git" "$stage/.git" \
      && rmdir "$stage/.dev-container-clone" \
      || { rm -rf "$stage"; die "staging worktree git history for '$proj' failed — the reason is above this line."; }
  else
    rm -rf "$stage"
    die "cannot create '$proj': $repo_root has no .git directory or worktree file."
  fi
  if [[ -d "$repo_root/$COMPOSE_DIR" ]]; then
    copy_devcontainer_dir "$repo_root" "$stage" \
      || { rm -rf "$stage"; die "staging $COMPOSE_DIR for '$proj' failed — the reason is above this line."; }
  fi
  if [[ -f "$repo_root/project.env" ]]; then
    cp "$repo_root/project.env" "$stage/project.env"
  fi
  if [[ -f "$repo_root/bin/dev-container" ]]; then
    mkdir -p "$stage/bin"
    cp "$repo_root/bin/dev-container" "$stage/bin/dev-container"
  fi
  local -a stage_items=()
  local item
  for item in .git "$COMPOSE_DIR" project.env bin; do
    [[ -e "$stage/$item" ]] && stage_items+=("$item")
  done
  tar -C "$stage" -cf "$stage.tar" "${stage_items[@]}" \
    || { rm -rf "$stage" "$stage.tar"; die "packing staging archive for '$proj' failed — the reason is above this line."; }
  local clone_rc=0
  docker run --rm -i --network none --user 0 \
      -v "$vol:/workspace" \
      "$engine_image" sh -c \
      'set -e; ws=$1; origin=$2; user=$3; cat_excludes=${5-}; src=$(mktemp -d); trap "rm -rf \"$src\"" EXIT; tar -C "$src" -xpf -; git config --global --add safe.directory "*"; git clone --quiet --no-hardlinks --no-checkout "$src" "$ws/.dev-container-clone"; mv "$ws/.dev-container-clone/.git" "$ws/.git"; rmdir "$ws/.dev-container-clone"; git -C "$ws" remote set-url origin "$origin"; git -C "$ws" reset --quiet --hard; git -C "$ws" config --local core.checkStat minimal; [ ! -d "$src/$4" ] || [ -d "$ws/$4" ] || { tar -C "$src" -cf - "$4" | tar -C "$ws" -xpf -; }; [ ! -f "$src/project.env" ] || [ -f "$ws/project.env" ] || cp "$src/project.env" "$ws/project.env"; [ ! -f "$src/bin/dev-container" ] || [ -f "$ws/bin/dev-container" ] || { mkdir -p "$ws/bin"; cp "$src/bin/dev-container" "$ws/bin/dev-container"; }; exclude=$(git -C "$ws" rev-parse --path-format=absolute --git-path info/exclude 2>/dev/null || git -C "$ws" rev-parse --git-path info/exclude 2>/dev/null || echo "$ws/.git/info/exclude"); case "$exclude" in /*) ;; *) exclude="$ws/$exclude" ;; esac; mkdir -p "$(dirname "$exclude")"; for p in "/$4/" "/project.env" "/bin/dev-container"; do grep -Fxq "$p" "$exclude" 2>/dev/null || echo "$p" >>"$exclude"; done; for cp in $cat_excludes; do [ -n "$cp" ] || continue; grep -Fxq "/$cp" "$exclude" 2>/dev/null || printf "/%s\n" "$cp" >>"$exclude"; done; mounts=$(awk -v ws="$ws/" "index(\$5, ws) == 1 { print \$5 }" /proc/self/mountinfo); set --; for m in $mounts; do set -- "$@" -path "$m" -prune -o; done; find "$ws" "$@" -exec chown -h "$user" {} +' sh "/workspace" "$origin_url" "$clone_owner" "$COMPOSE_DIR" "$excludes_sp" < "$stage.tar" \
    || clone_rc=$?
  rm -rf "$stage" "$stage.tar"
  (( clone_rc == 0 )) || die "cloning into '$proj' failed — the reason is above this line."

  apply_checkout_git_identity "$proj"

  local vol_dir=""
  if [[ -n "${DOCKER_STUB_STATE:-}" && -d "$DOCKER_STUB_STATE/volumes/$vol" ]]; then
    vol_dir="$DOCKER_STUB_STATE/volumes/$vol"
  fi
  local target_dir="${dir:-$vol_dir}"
  if [[ -n "$target_dir" && -d "$target_dir" ]]; then
    if [[ -d "$repo_root/$COMPOSE_DIR" && ! -d "$target_dir/$COMPOSE_DIR" ]]; then
      copy_devcontainer_dir "$repo_root" "$target_dir"
    fi
    if [[ -f "$repo_root/project.env" && ! -f "$target_dir/project.env" ]]; then
      cp "$repo_root/project.env" "$target_dir/project.env"
    fi
    if [[ -f "$repo_root/bin/dev-container" && ! -f "$target_dir/bin/dev-container" ]]; then
      mkdir -p "$target_dir/bin"
      cp "$repo_root/bin/dev-container" "$target_dir/bin/dev-container"
    fi
    adopt_exclude_project_files "$target_dir"
    slot_repos_exclude_in_dir "$target_dir" "$catalog"

    local copy_file
    local -a copy_files
    read -ra copy_files <<<"$SLOT_COPY_FILES"
    for copy_file in ${copy_files[@]+"${copy_files[@]}"}; do
      [[ -f "$repo_root/$copy_file" ]] || continue
      echo "▸ copying $copy_file"
      mkdir -p "$(dirname "$target_dir/$copy_file")"
      cp "$repo_root/$copy_file" "$target_dir/$copy_file"
    done

    create_mount_dirs "$target_dir"

    mkdir -p "$target_dir/.local"
    local handoff
    for handoff in "$repo_root"/.local/handoff-*; do
      [[ -d "$handoff" ]] || continue
      echo "▸ linking .local/$(basename "$handoff")"
      ln -s "$handoff" "$target_dir/.local/$(basename "$handoff")"
    done

    if [[ -n "${dir:-}" ]]; then
      clone_repos_in_dir "$target_dir" "$selected_repos" || {
        die "cloning extra repositories into '$target_dir' failed — the reason is above this line."
      }
    else
      clone_repos_in_volume "$proj" "$selected_repos" "$excludes_nl" || {
        remove_slot_volume "$proj" || true
        die "could not set up repositories in the volume of '$proj' — the reason is above this line."
      }
    fi
    apply_checkout_check_stat "$target_dir"
  else
    local copy_file
    local -a copy_files
    read -ra copy_files <<<"$SLOT_COPY_FILES"
    for copy_file in ${copy_files[@]+"${copy_files[@]}"}; do
      [[ -f "$repo_root/$copy_file" ]] || continue
      echo "▸ copying $copy_file"
      slot_helper_run "$proj" sh -c 'mkdir -p "$(dirname "$1")" && cat >"$1"' sh "$copy_file" <"$repo_root/$copy_file"
    done
    clone_repos_in_volume "$proj" "$selected_repos" "$excludes_nl" || {
      remove_slot_volume "$proj" || true
      die "could not set up repositories in the volume of '$proj' — the reason is above this line."
    }
  fi

  if (( $(printf '%s' "$selected_repos" | jq 'length') > 0 )); then
    apply_checkout_git_identity "$proj"
  fi

  ACQUIRE_STATE_REPOS_JSON=$(slot_repos_to_state_entries "$selected_repos")
  if [[ -n "${SLOT_REPOS_FILE:-}" ]] && (( $(printf '%s' "$selected_repos" | jq 'length') > 0 )); then
    slot_repos_write_state "$proj" "$ACQUIRE_STATE_REPOS_JSON"
  fi

  lock_acquire
  resolve_slot_ports "$proj" check-busy || die "cannot create '$name': the reason is above this line."
  lock_release

  ensure_shared_volumes

  sync_slot_env_identity "$proj" "$proj"

  run_slot_install "$name" "" "$proj"
  drop_leftover_slot_images "$proj"
  build_slot_image "" "$proj" "${2:-0}"
  echo "▸ starting compose project '$proj' on $(ports_summary "$proj")"
  local overlay
  while IFS= read -r overlay; do
    echo "  with the overlay $overlay"
  done < <(slot_overlay_files "$proj")
  if ! slot_compose "$proj" up -d; then
    slot_compose "$proj" down --remove-orphans || true
    die "starting compose project '$proj' failed — the reason is above this line."
  fi
  sweep_dangling_slot_images "$proj"

  SLOT_DIR=""
  SLOT_ID="$proj"
}

finish_acquire() {
  local dir="$1" slot_id="$2" holder="$3" owner="$4" ephemeral="${5:-0}" idle_limit="${6:-}"
  [[ -n "$slot_id" ]] || slot_id=$(slot_id_of "$dir")
  local name; name=$(slot_name_of "$slot_id")
  local target="${dir:-$slot_id}"
  local ssh_port
  ssh_port=$(slot_port "$target" "$PRIMARY_PORT")
  [[ -n "$ssh_port" && "$ssh_port" != 0 ]] || die "'$slot_id' has no $PRIMARY_PORT port recorded — its compose file may not expose one, or every path that should have repaired this already ran and still failed."

  local epoch; epoch=$(now_epoch)
  local key="$STATE/keys/${slot_id}-${epoch}"
  rm -f "$STATE/keys/${slot_id}-"* 2>/dev/null || true
  ssh-keygen -q -N '' -t ed25519 -C "$holder" -f "$key"
  chmod 600 "$key"

  install_lease_key "$dir" "$slot_id" "$key.pub"
  sync_slot_ssh_key "$target" "$(cat "$key.pub")"

  mkdir -p "$STATE/lease-tokens"
  chmod 700 "$STATE/lease-tokens" 2>/dev/null || true
  local raw_token token_file token_sha256
  raw_token=$(od -An -tx1 -N32 /dev/urandom 2>/dev/null | tr -d ' \n') || raw_token=""
  if [[ ! "$raw_token" =~ ^[0-9a-f]{64}$ ]]; then
    raw_token=$(openssl rand -hex 32 | tr 'A-F' 'a-f' | tr -d ' \n')
  fi
  [[ "$raw_token" =~ ^[0-9a-f]{64}$ ]] || die "could not generate a lease token for '$slot_id'"
  token_file=$(lease_token_file_of "$slot_id")
  (
    umask 077
    printf '%s\n' "$raw_token" >"${token_file}.tmp.$$" \
      && chmod 600 "${token_file}.tmp.$$" \
      && mv "${token_file}.tmp.$$" "$token_file"
  ) || die "could not write lease token for '$slot_id'"
  token_sha256=$(printf '%s' "$raw_token" | adopt_sha256)
  raw_token=""

  local slot_repos_json
  slot_repos_json="${ACQUIRE_STATE_REPOS_JSON:-$(slot_repos_read_state "$slot_id")}"
  caller_commit_or_abort "$dir" "$slot_id"
  write_lease "$(lease_file_of "$slot_id")" "$holder" "$slot_id" "$epoch" "$key" "$ssh_port" "$owner" "$repo_root" "$token_sha256" "$ephemeral" "$idle_limit" "$slot_repos_json"
  RESERVED_LEASE=""
  write_holder_file "$dir" "$holder" "$owner" "$slot_id" "$epoch"

  local check_target; check_target=$(slot_check_target "$dir" "$slot_id")
  [[ -n "$check_target" ]] && warn_unproven_branches "$check_target" "⚠ '$slot_id' already holds branch(es) not proved to be in origin/$DEFAULT_BRANCH, from before this lease — not yours; check before assuming they're redundant:"

  echo
  echo "slot '$slot_id' leased to $holder: ${dir:-$slot_id}"
  local effective_idle
  effective_idle=$(lease_effective_idle_limit "$IDLE_LIMIT" "$idle_limit")
  echo "  it has no term: it stays live while it is in use — a '$CALLER run $name -- <cmd>', or container CPU, within $(fmt_duration "$effective_idle")."
  echo "  the shared key no longer opens this slot — only $key does."
  if [[ "${DEV_CONTAINER_PROJECTS_MODE:-}" == "volume" ]]; then
    echo "  run commands inside the slot with: $CALLER run $name -- <cmd>"
    cat <<JSON
  {
    "id": "$slot_id",
    "name": "$SLOT_PROJECT_PREFIX slot: $name"
  }
JSON
  else
    echo "  ssh -i $key -p $ssh_port node@localhost"
    echo "           first connect asks to accept the host key — do it from here."
    echo "           if ssh refuses with a changed host key, clear the old one on your machine first:"
    echo "    ssh-keygen -R '[localhost]:$ssh_port'"
    echo
    echo "  paste into an agent tool's ssh target config:"
    cat <<JSON
  {
    "id": "$slot_id",
    "name": "$SLOT_PROJECT_PREFIX slot: $name",
    "sshHost": "node@localhost",
    "sshPort": $ssh_port,
    "sshUser": "node",
    "sshKey": "$key"
  }
JSON
  fi

  allow_hosts_report "$slot_id"

  provision_slot "$dir" "$slot_id" \
    || die "'$slot_id' is leased to $holder but was not provisioned — the reason and the fix are above."
}

try_acquire_once() {
  sweep_dead_reservations

  ACQUIRE_BLOCKED=""
  if memory_floor_blocks; then
    ACQUIRE_BLOCKED=memory
    return 1
  fi
  ACQUIRE_BLOCKED=cap
  machine_cap_load
  (( $(machine_in_use) < MACHINE_CAP )) || return 1
  if [[ -f "$STATE/limits.json" && -z "${ACQUIRE_SESSION_REF:-}" ]]; then
    ACQUIRE_BLOCKED=missing_ref
    return 1
  fi
  if [[ -n "${ACQUIRE_SESSION_REF:-}" ]]; then
    session_cap_load "$ACQUIRE_SESSION_REF"
    if [[ -n "$SESSION_CAP" ]] && (( $(session_in_use "$ACQUIRE_SESSION_REF") >= SESSION_CAP )); then
      ACQUIRE_BLOCKED=session_cap
      return 1
    fi
  fi
  ACQUIRE_BLOCKED=""

  local name; name=$(default_slot_name)
  local idx; idx=$(slot_index_of "$name")
  if (( idx <= SLOT_INDEX_CEILING )); then
    echo "▸ creating '$name' ($(machine_in_use)/$MACHINE_CAP leased on this machine)"
    ACQUIRE_SETUP=create ACQUIRED_DIR="" ACQUIRED_ID=$(slot_id_of "$name") ACQUIRED_NAME="$name"
    return 0
  fi

  return 1
}

resync_node_modules() {
  local name="$1" dir="$2" sid="$3"
  [[ -n "$PNPM_STORE_VOLUME" ]] || return 0
  compose_running "$dir" "$sid" || {
    echo "  ! '$name' has no running container — skipping the node_modules resync" >&2
    return 0
  }

  local check
  check=$(cmd_run "$name" -- "$COMPOSE_DIR/node-modules-drift-check.sh" 2>/dev/null) || check=""
  if [[ -z "$check" ]]; then
    echo "  ! '$name': could not check node_modules against pnpm-lock.yaml — leaving it as is" >&2
    return 0
  fi

  if [[ "$check" == *drift* ]]; then
    echo "▸ '$name': node_modules is stale against pnpm-lock.yaml — running pnpm install"
    if ( install_slot "$dir" "$sid" ); then
      echo "  node_modules resynced"
    else
      echo "  ! pnpm install failed for '$name' — node_modules is still stale; the lease stays valid, fix it yourself with '$CALLER install $name'" >&2
    fi
  else
    echo "▸ '$name': node_modules already matches pnpm-lock.yaml"
  fi
}

slot_check_target() {
  local dir="$1" sid="$2"
  local check_dir="${dir:-${DOCKER_STUB_STATE:+$DOCKER_STUB_STATE/volumes/${sid}-workspace}}"
  if [[ -n "$check_dir" && -d "$check_dir" ]]; then
    echo "$check_dir"
  elif [[ "$(spec_of "$sid")" == vol:* ]]; then
    echo "$sid"
  fi
}

ACQUIRE_REASON=""
ACQUIRE_BLOCKED=""
slot_acquire_verdict() {
  local dir="$1" sid="$2" fast="${3:-0}"
  local check_dir="${dir:-${DOCKER_STUB_STATE:+$DOCKER_STUB_STATE/volumes/${sid}-workspace}}"
  ACQUIRE_REASON=""

  if slot_unbuilt_reason "$dir" "$sid" >/dev/null; then
    ACQUIRE_REASON="unbuilt"
    return 1
  fi

  local lease; lease=$(lease_file_of "$sid")
  if [[ -f "$lease" ]]; then
    local holder
    holder=$(lease_field "$lease" holder)
    if ! lease_is_live "$lease"; then
      ACQUIRE_REASON="idle-unreleased:$holder"
    else
      ACQUIRE_REASON="leased:$holder"
    fi
    return 1
  fi

  if [[ -f "$(parked_file_of "$sid")" ]]; then
    ACQUIRE_REASON="parked"
    return 1
  fi

  local check_target; check_target=$(slot_check_target "$dir" "$sid")

  if target_is_facts "$check_target"; then
    facts_of "$check_target" >/dev/null
    local is_norepo=0
    if facts_norepo "$check_target"; then
      is_norepo=1
    elif facts_unreadable "$check_target"; then
      ACQUIRE_REASON="unreadable:facts"
      return 1
    fi
    if (( fast )); then
      if (( ! is_norepo )) && { [[ -n "$(facts_lines "$check_target" status)" || -n "$(facts_lines "$check_target" stash)" ]]; }; then
        ACQUIRE_REASON="dirty:uncommitted-or-stashed (fast: not delivery-checked)"
        return 1
      fi
      local _path _lbl _col _url _slug _ro df
      while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
        if facts_lines "$check_target" clone | grep -qxF "$_path"; then
          df=$(facts_file "$check_target" "$_path")
          facts_of "$check_target" "$_path" >/dev/null
          if facts_unreadable "$df" || [[ -n "$(facts_lines "$df" status)" || -n "$(facts_lines "$df" stash)" ]]; then
            ACQUIRE_REASON="dirty:${_col} uncommitted-or-stashed (fast: not delivery-checked)"
            return 1
          fi
        fi
      done < <(slot_catalog_repos_iter "$check_target")
    else
      if ! slot_is_clean_for_reuse "$check_target"; then
        ACQUIRE_REASON="dirty:$(slot_dirty_column "$check_target")"
        return 1
      fi
    fi

    if (( ! is_norepo )); then
      slot_worktrees_of "$check_target"
      local unreadable=0 wt
      for wt in "${WORKTREES[@]}"; do
        case "$wt" in
          /workspace|/workspace/*) ;;
          *) unreadable=$((unreadable + 1)) ;;
        esac
      done
      if (( unreadable > 0 )); then
        ACQUIRE_REASON="unreadable:$unreadable"
        return 1
      fi
    fi

    ACQUIRE_REASON="acquirable"
    return 0
  fi

  if [[ -n "$check_dir" && -d "$check_dir" && -e "$check_dir/.git" ]] \
     && ! git -C "$check_dir" rev-parse --git-dir >/dev/null 2>&1; then
    ACQUIRE_REASON="unreadable:git"
    return 1
  fi

  if (( fast )); then
    if [[ -n "$check_dir" && -d "$check_dir" && -e "$check_dir/.git" ]] \
       && { [[ -n "$(git -C "$check_dir" status --porcelain 2>/dev/null)" ]] \
            || [[ -n "$(git -C "$check_dir" stash list 2>/dev/null)" ]]; }; then
      ACQUIRE_REASON="dirty:uncommitted-or-stashed (fast: not delivery-checked)"
      return 1
    fi
    local _path _lbl _col _url _slug _ro sub_dir
    while IFS=$'\037' read -r _path _lbl _col _url _slug _ro; do
      sub_dir="$check_dir/$_path"
      if [[ -f "$sub_dir/.git/HEAD" || -f "$sub_dir/.git" ]] \
         && { [[ -n "$(git -C "$sub_dir" status --porcelain 2>/dev/null)" ]] \
              || [[ -n "$(git -C "$sub_dir" stash list 2>/dev/null)" ]]; }; then
        ACQUIRE_REASON="dirty:${_col} uncommitted-or-stashed (fast: not delivery-checked)"
        return 1
      fi
    done < <(slot_catalog_repos_iter "$check_dir")
  else
    if [[ -n "$check_dir" && -d "$check_dir" ]] && ! slot_is_clean_for_reuse "$check_dir"; then
      ACQUIRE_REASON="dirty:$(slot_dirty_column "$check_dir")"
      return 1
    fi
  fi

  if [[ -n "$check_dir" && -d "$check_dir" && -e "$check_dir/.git" ]]; then
    slot_worktrees_of "$check_dir"
    local unreadable=0 wt mapped_wt
    for wt in "${WORKTREES[@]}"; do
      mapped_wt=$(slot_map_workspace_path "$check_dir" "$wt")
      [[ -d "$mapped_wt" ]] || unreadable=$((unreadable + 1))
    done
    if (( unreadable > 0 )); then
      ACQUIRE_REASON="unreadable:$unreadable"
      return 1
    fi
  fi

  ACQUIRE_REASON="acquirable"
  return 0
}
