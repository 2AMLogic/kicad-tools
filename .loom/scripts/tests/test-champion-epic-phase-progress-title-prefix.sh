#!/usr/bin/env bash
# Exercise the installed phase-progress decision and its user-visible message (#5837).
set -eu
test_dir=$(cd "$(dirname "$0")" && pwd)
source "$test_dir/lib/assert.sh"
doc="$test_dir/../../../.claude/commands/loom/champion-epic.md"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
awk '/^canonicalize_phase\(\) \{/{p=1} p{print} p && /^}/{exit}' "$doc" > "$tmp/canon"
awk '/^PHASE_ISSUES=\$\(printf/{p=1} p{print} /^    # Any epic-text gate status/{exit}' "$doc" > "$tmp/decision"
# End the progress branch before it reads the epic body and posts to GitHub.
printf '    echo "$PROGRESS_LINE"\nfi\n' >> "$tmp/decision"
awk '/^PHASE_PAGE_FULL=/{print;exit}' "$doc" > "$tmp/page"
progress() {
  PHASE=4 EPIC_NUMBER=5784 CANONICAL_PHASE=4 CANDIDATE_PHASE_ISSUES="$1" bash -eu -c '
    source "$1/canon"
    source "$1/page"
    source "$1/decision"
  ' _ "$tmp"
}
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
echo "Results: $TESTS_PASSED/$TESTS_RUN passed, $TESTS_FAILED failed"
[[ $TESTS_FAILED -eq 0 ]]
