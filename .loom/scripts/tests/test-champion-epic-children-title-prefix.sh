#!/usr/bin/env bash
# Exercise the installed child's strong/weak discovery against the #5784 title convention.
set -uo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPTS_DIR="$(cd "$TEST_DIR/.." && pwd)"

# Two `..` reaches repo-root/.claude/commands/loom for an INSTALLED copy
# (SCRIPTS_DIR is .loom/scripts there); one `..` reaches defaults/.claude/
# commands/loom when running inside a bare source checkout -- probe both
# rather than hard-coding one (#6725).
if [[ -d "$SCRIPTS_DIR/../../.claude/commands/loom" ]]; then
    PROMPT_DIR="$(cd "$SCRIPTS_DIR/../../.claude/commands/loom" && pwd)"
else
    PROMPT_DIR="$(cd "$SCRIPTS_DIR/../.claude/commands/loom" && pwd)"
fi
CHAMPION_COMMON_MD="$PROMPT_DIR/champion-common.md"

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

TESTS_RUN=0
TESTS_PASSED=0
TESTS_FAILED=0

assert_eq() {
    local expected="$1" actual="$2" msg="$3"
    TESTS_RUN=$((TESTS_RUN + 1))
    if [[ "$expected" == "$actual" ]]; then
        TESTS_PASSED=$((TESTS_PASSED + 1))
        echo -e "  ${GREEN}PASS${NC}: $msg"
    else
        TESTS_FAILED=$((TESTS_FAILED + 1))
        echo -e "  ${RED}FAIL${NC}: $msg"
        echo "    Expected: '$expected'"
        echo "    Actual:   '$actual'"
    fi
}

RF_TMP="$(mktemp -d)"; trap 'rm -rf "$RF_TMP"' EXIT
awk '/^discover_epic_children\(\) \{/{f=1} f{print} f&&/^\}/{exit}' "$CHAMPION_COMMON_MD" > "$RF_TMP/fn.sh"
[[ -s "$RF_TMP/fn.sh" ]] || { echo -e "  ${RED}FAIL${NC}: discover_epic_children not found in $CHAMPION_COMMON_MD"; exit 1; }

cat > "$RF_TMP/gh" <<'STUB'
#!/usr/bin/env bash
args="$*"; jqexpr=""; prev=""
for a in "$@"; do [[ "$prev" == "--jq" ]] && jqexpr="$a"; prev="$a"; done
emit() { if [[ -n "$jqexpr" ]]; then printf '%s' "$1" | jq -rc "$jqexpr"; else printf '%s' "$1"; fi; }
case "$1 $2" in
  "api repos/o/r/issues/"*) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
  "issue list")
    case "$args" in
      *'--label=loom:epic-phase'*) emit "${LABEL_PAGE:-[]}" ;;
      *'in:title,body'*) [[ -z "${FAIL_TITLE:-}" ]] || exit 1; emit "${TITLE_PAGE:-[]}" ;;
      *) emit '[]' ;;
    esac ;;
  "issue view")
    if [[ "$args" == *'--json body'* ]]; then emit '{"body":""}'; else emit '{"state":"CLOSED"}'; fi ;;
esac
STUB
chmod +x "$RF_TMP/gh"

# run_discover <env assignments...> -> "STRONG_OPEN|STRONG_CLOSED|WEAK_OPEN|WEAK_CLOSED|SOURCES|COMPLETE"
run_discover() {
    env PATH="$RF_TMP:$PATH" "$@" bash -c '
        source "$1"; discover_epic_children o/r 5784
        # "|" separators: an empty EPIC_CHILD_SOURCES must not collapse into
        # the next field the way a run of IFS whitespace would under `read`.
        printf "%s|%s|%s|%s|%s|%s\n" "$EPIC_CHILD_STRONG_OPEN" "$EPIC_CHILD_STRONG_CLOSED" \
            "$EPIC_CHILD_WEAK_OPEN" "$EPIC_CHILD_WEAK_CLOSED" "$EPIC_CHILD_SOURCES" "${EPIC_CHILD_DISCOVERY_COMPLETE:-unset}"
    ' _ "$RF_TMP/fn.sh" 2>/dev/null
}

labelled='[{"number":5785,"state":"CLOSED","body":"","title":"[Epic #5784] Phase 1: closed"},
           {"number":9999,"state":"OPEN","body":"","title":"[Epic #57840] Phase 2: other epic"},
           {"number":9998,"state":"OPEN","body":"","title":"Reference to [Epic #5784] Phase 2"}]'
titles='[{"number":5785,"state":"CLOSED"},{"number":5786,"state":"OPEN"}]'
assert_eq "0|1|1|0|phase-marker,prose-reference|yes" \
    "$(run_discover LABEL_PAGE="$labelled" TITLE_PAGE="$titles")" \
    "only the exact labelled title is strong; overlapping sources count once and the unlabelled open title stays visible"
assert_eq "0|0|1|1|prose-reference|yes" "$(run_discover TITLE_PAGE="$titles")" \
    "unlabelled titles alone provide weak evidence for the epic close guard"
assert_eq "0|0|0|0||no" "$(run_discover FAIL_TITLE=1)" "failed title search is incomplete"
full_page=$(jq -nc '[range(200) | {number:(9000+.),state:"OPEN"}]')
assert_eq "0|0|200|0|prose-reference|no" "$(run_discover TITLE_PAGE="$full_page")" "full title page is incomplete"

echo "Results: $TESTS_PASSED/$TESTS_RUN passed, $TESTS_FAILED failed"
[[ $TESTS_FAILED -eq 0 ]]
