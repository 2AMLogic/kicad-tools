#!/usr/bin/env bash
# Exercise the installed phase-progress decision and its user-visible message (#5837).
set -eu
test_dir=$(cd "$(dirname "$0")" && pwd)
source "$test_dir/lib/assert.sh"
doc="$test_dir/../../../.claude/commands/loom/champion-epic.md"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
awk '/^canonicalize_phase\(\) \{/{p=1} p{print} p && /^}/{exit}' "$doc" > "$tmp/canon"
# Run both installed reads against independent forge pages. Keep the real
# creation and completion branches, stopping before either can write.
awk '/^CANDIDATE_PHASE_ISSUES=\$\(\$/{p=1} p && /^```/{exit} p' "$doc" > "$tmp/create"
awk '/^CANDIDATE_PHASE_ISSUES=\$\(gh/{p=1} p && /^    # Any epic-text gate status/{exit} p' "$doc" > "$tmp/decision"
printf '    echo "$PROGRESS_LINE"\nfi\n' >> "$tmp/decision"

gh() {
  case "$*" in
    *'--label=loom:epic-phase'*) printf '%s\n' "$LABEL_PAGE" ;;
    *'--search="[Epic #5784] Phase 4" in:title'*) [[ $TITLE_PAGE != fail ]] && printf '%s\n' "$TITLE_PAGE" ;;
    'issue view '*) echo 1 ;; # Existing standdown comment
    *) return 1 ;;
  esac
}
export -f gh
run_phase() {
  LABEL_PAGE="$2" TITLE_PAGE="$3" bash -eu -c '
    source "$1/canon"
    PHASE=4 EPIC_NUMBER=5784 CANONICAL_PHASE=4 GH_READ=gh
    for epic in 5784; do
      source "$1/$2"
      if [[ $2 == create ]]; then echo "existing=$EXISTING_COUNT"; fi
    done
  ' _ "$tmp" "$1"
}
progress() { run_phase decision "$1" "${2:-[]}"; }
closed='{"number":5798,"state":"CLOSED","body":"","title":"[Epic #5784] Phase 4: deconfound length tuning"}'
assert_contains "$(progress "[$closed]")" 'Phase 4 complete!' 'complete read of the historical Phase 4 title advances'
assert_contains "$(progress "[$(jq -c '.state="OPEN"' <<<"$closed")]")" '0 closed / 1 total' 'an open title-only child blocks progression'
assert_contains "$(progress '[]')" 'Count unavailable' 'a prose-tracked phase does not claim zero work'
# Only one of the newest 500 candidates belongs to this phase. Its closed
# state cannot establish completion while an older open row might be missing.
full=$(jq -nc --argjson child "$closed" '[$child] + [range(499) | {
  number:(7000 + .), state:"CLOSED", body:"", title:"Another epic"
}]')
assert_contains "$(progress "$full")" '1 closed / 1 total (lower bound:' \
  'a full page with one visible closed child reports progress and defers advancement'
open=$(jq -c '.number=5800 | .state="OPEN" | del(.body)' <<<"$closed")
assert_eq 'existing=1' "$(run_phase create '[]' "[$open]")" \
  'an unlabelled exact title prevents duplicate creation'
assert_contains "$(progress "[$closed]" "[$closed,$open]")" '1 closed / 2 total' \
  'an open unlabelled title prevents advancement and a duplicate hit counts once'
near=$(jq -nc '["[Epic #57840] Phase 4", "[Epic #5784] Phase 40", "[Epic #5784] Phase 4A", "See [Epic #5784] Phase 4"] | to_entries | map({number:.key,title:.value,state:"OPEN"})')
assert_eq 'existing=0' "$(run_phase create '[]' "$near")" 'search near-matches allow creation'
assert_contains "$(progress "[$closed]" "$full")" 'lower bound:' 'a full title page defers advancement'
full_noise=$(jq -c 'map(.title="Unrelated")' <<<"$full")
assert_contains "$(run_phase create '[]' "$full_noise")" 'Defer creation' 'a full title page cannot prove absence'
assert_eq '' "$(progress "[$closed]" fail 2>/dev/null)" 'a failed title read defers advancement'
assert_eq '' "$(run_phase create '[]' fail 2>/dev/null)" 'a failed title read defers creation'
echo "Results: $TESTS_PASSED/$TESTS_RUN passed, $TESTS_FAILED failed"
[[ $TESTS_FAILED -eq 0 ]]
