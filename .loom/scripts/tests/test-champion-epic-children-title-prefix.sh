#!/usr/bin/env bash
# Historical title-only phase children (#5791, #10735) and an unlabelled control.
set -eu
test_dir=$(cd "$(dirname "$0")" && pwd)
source "$test_dir/lib/assert.sh"
docs="$test_dir/../../../.claude/commands/loom"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
awk '/^discover_epic_children\(\) \{/{p=1} p{print} p && /^}/{exit}' "$docs/champion-common.md" > "$tmp/discover"
awk '/^# Step 0a routing/{p=1} /^\x60\x60\x60$/ && p{exit} p{print}' "$docs/champion-epic.md" > "$tmp/route"

cat > "$tmp/gh" <<'STUB'
#!/usr/bin/env bash
case "$*" in
  *--label=loom:epic-phase*)
    jq -nc '[5785,5786,5787,5798] | to_entries | map({
      number:.value, title:("[Epic #5784] Phase " + ((.key+1)|tostring) + ": task"),
      body:"", state:"CLOSED"}) + [
      {number:6000,title:"[Epic #57840] Phase 1: other epic",body:"",state:"OPEN"},
      {number:6001,title:"Follow-up to [Epic #5784] Phase 2",body:"",state:"OPEN"}]' ;;
  *in:title,body*)
    # The title search also returns one of the labelled issues.
    printf '%s\n' '[{"number":5785,"state":"CLOSED"},{"number":6002,"state":"OPEN"}]' ;;
  *'issue view'*) echo "" ;;
  *) echo '[]' ;;
esac
STUB
chmod +x "$tmp/gh"
# The shipped function probes optional evidence with pipelines that can return 1.
result=$(PATH="$tmp:$PATH" GH_READ=gh bash -c '
  source "$1"
  discover_epic_children fixture/repo 5784
  source "$2"
  printf "%s %s %s %s %s %s" "$EPIC_CHILD_STRONG_CLOSED" "$EPIC_CHILD_STRONG_OPEN" \
    "$EPIC_CHILD_WEAK_CLOSED" "$EPIC_CHILD_WEAK_OPEN_NUMS" "$EPIC_CHILD_DISCOVERY_COMPLETE" "$STEP0A_OUTCOME"
' _ "$tmp/discover" "$tmp/route")
assert_eq '4 0 0 #6002 yes downgraded-weak-open' "$result" \
  "all four #5784 titles count once, and the open unlabelled reference goes to the operator"
echo "Results: $TESTS_PASSED/$TESTS_RUN passed, $TESTS_FAILED failed"
[[ $TESTS_FAILED -eq 0 ]]
