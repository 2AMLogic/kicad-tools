#!/usr/bin/env bash
# Run both installed phase checks against the same labelled and title-search pages.
set -eu
prompt="$(dirname "$0")/../../../.claude/commands/loom/champion-epic.md"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
awk '/^canonicalize_phase\(\) \{/ {section++}
     section && /^```/ {active=0}
     /^canonicalize_phase\(\) \{/ {active=1}
     active {print > (dir "/phase-" section)}' dir="$scratch" "$prompt"
cd "$scratch"
mkdir -p .loom/scripts
cat > gh <<'STUB'
#!/usr/bin/env bash
case "$*" in
  *'--label=loom:epic-phase'*) echo "$LABELLED" ;;
  *'in:title -label:loom:epic-phase'*) [[ "$TITLES" != failed ]] && echo "$TITLES" ;;
  *'--json body,comments'*) echo '{"body":"Phase 5 tracks #7856","comments":[]}' ;;
  *'--json comments'*) echo '{"comments":[]}' ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
STUB
cat > .loom/scripts/post-comment.sh <<'STUB'
#!/usr/bin/env bash
echo "$*"
STUB
chmod +x gh .loom/scripts/post-comment.sh
export PATH="$PWD:$PATH" GH_READ=gh EPIC_NUMBER=6441 PHASE=5 PHASE_MARKER=loom:epic:6441:phase:5
export LABELLED TITLES
run_phase() {
  # The prompt runs inside Champion's epic loop; 'continue' defers this epic.
  bash -c 'for epic in "$EPIC_NUMBER"; do source "$1"; done' _ "phase-$1"
}
check() {
  local result
  result=$(run_phase "$1")
  if [[ "$result" != *"$2"* ]]; then
    echo "Expected '$2' in phase check $1 output: $result" >&2
    exit 1
  fi
  echo "PASS $2"
}

LABELLED='[{"number":6447,"title":"[Epic #6441] Phase 5: confirmed","body":"","state":"CLOSED"}]'
TITLES='[{"number":7856,"title":"[Epic #6441] Phase 5: open","state":"OPEN"},
         {"number":6447,"title":"[Epic #6441] Phase 5: overlapping result","state":"CLOSED"},
         {"number":100,"title":"[Epic #64410] Phase 5: wrong parent","state":"OPEN"},
         {"number":101,"title":"[Epic #6441] Phase 50: wrong phase","state":"OPEN"},
         {"number":102,"title":"Follow-up to [Epic #6441] Phase 5","state":"OPEN"}]'
check 1 'Found 2 existing issue(s)'
check 2 '1 closed / 2 total'
LABELLED='[]'
TITLES='[{"number":7856,"title":"[Epic #6441] Phase 5: open","state":"OPEN"}]'
check 1 'Found 1 existing issue(s)'
check 2 '0 closed / 1 total'
TITLES=$(jq -c '.[0].state="CLOSED"' <<< "$TITLES")
check 2 'Awaiting a confirmed phase child'
TITLES='[]'
check 2 'count unavailable'
TITLES=failed
check 1 'Defer creation'
check 2 'lower bound'
LABELLED='[{"number":6447,"title":"[Epic #6441] Phase 5: confirmed","body":"","state":"CLOSED"}]'
TITLES=$(jq -nc '[range(200) | {number:(9000+.),title:"unrelated",state:"OPEN"}]')
check 2 'lower bound'
TITLES='[]'
check 2 'Phase 5 complete!'
