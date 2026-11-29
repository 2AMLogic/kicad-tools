#!/usr/bin/env bash
# test-champion-epic-children-title-prefix.sh - Regression test for #5791.
#
# THE FAILURE MODE THIS GUARDS AGAINST
#
# champion-common.md's `discover_epic_children` had four containment/prose
# sources: (a) `loom:epic-phase` issues carrying the
# `<!-- loom:epic:$N:phase:M -->` marker, (b) native GitHub sub-issues, (c)
# `- [ ] #N` task-list entries in the EPIC'S OWN BODY, and (d) weak prose
# references matching the literal string "Epic #$N" in another issue's body.
#
# None of these recognize an epic whose phase children were filed directly
# (by the operator or another role) using only the
# `[Epic #N] Phase M: ...` TITLE convention plus a `Part of #N (Phase M)`
# body back-reference -- the exact shape Champion's own Step 3 template
# produces, just filed by someone else. This happened twice on this repo:
#
#   - #5774: children #5775/#5776/#5777 were listed only in an operator
#     COMMENT (source (c) reads the epic's BODY, not comments).
#   - #5784: children #5785/#5786/#5787 have no listing comment at all --
#     their bodies say "Part of #5784 (Phase 1)", not the literal "Epic
#     #5784" phrase source (d) searches for, and the epic body never lists
#     them as a task list. All four sources returned zero for both epics.
#
# The fix adds source (e): search for issues titled "[Epic #$N] Phase "
# (the literal prefix champion-epic.md's own Step 3 template emits)
# regardless of who authored them, verified as a genuine PREFIX match (not
# merely a substring anywhere in the title), and fold matches into the
# STRONG (containment) evidence set alongside (a)/(b)/(c).
#
# Re-port onto 2AMLogic/loom 0.20.51 (#10735): that base's own
# discover_epic_children already uses the letter (e) for its
# `<!-- loom:parent #N -->` source and (f) for park-record refs, so the
# title-prefix source is lettered (g) here. It also joined that base's
# incomplete-read handling (loom #10935): the list is fetched UNFILTERED and
# narrowed locally with `jq --arg`, and a failed read or a full page marks
# discovery incomplete instead of reading as "no children".
#
# `discover_epic_children` is prose an LLM instance reads and executes, not a
# standalone script (same situation as
# test-champion-epic-phase-marker-normalization.sh) -- so this file mirrors
# the documented title-prefix filter and strong/weak union logic in local
# functions, exercises them against fixtures reproducing #5774's and #5784's
# exact shapes, and pins the shipped markdown's exact snippets with
# assert_doc_contains, catching drift between the two.
#
# What this asserts:
#   1. title_prefix_filter() recognizes "[Epic #$N] Phase M: ..." titles for
#      the target epic number and rejects titles that only CONTAIN the
#      phrase mid-string (not a genuine prefix), titles for a different
#      epic, and titles missing the trailing "Phase " space.
#   2. The #5784 shape end-to-end: three candidates titled "[Epic #5784]
#      Phase N: ..." whose bodies say "Part of #5784 (Phase N)" (no phase
#      marker, no sub-issue, no epic-body task-list entry, no literal "Epic
#      #5784" phrase) are found as STRONG evidence via title-prefix ALONE.
#   3. The #5774 shape: the same holds for #5775/#5776/#5777 against epic
#      #5774.
#   4. A title that merely mentions "[Epic #N] Phase" without being a genuine
#      prefix (e.g. a re-titled issue with the phrase relocated) is excluded
#      from the strong set -- the prefix check is not a bare substring test.
#   5. Doc pins: champion-common.md defines source (g), folds it into the
#      STRONG union alongside upstream's (a)/(b)/(c)/(e), tracks it in
#      EPIC_CHILD_SOURCES as "title-prefix", and wires it into
#      EPIC_CHILD_DISCOVERY_COMPLETE (explicit failure branch + full-page
#      check), so a failed title-prefix read never reads as "no children".
#   6. Real-function check: the discover_epic_children text actually shipped
#      in champion-common.md is extracted and run against a stubbed `gh`, so
#      the #5784 shape is found through the SHIPPED code path and not only
#      through the mirror above: epic boundary, prefix-vs-mention boundary,
#      dedupe against upstream's parent-marker source, strong-vs-weak
#      grading, and the incomplete-read flag.
#
# Usage:
#   ./.loom/scripts/tests/test-champion-epic-children-title-prefix.sh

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

assert_doc_contains() {
    local file="$1" needle="$2" msg="$3"
    TESTS_RUN=$((TESTS_RUN + 1))
    if grep -qF -- "$needle" "$file"; then
        TESTS_PASSED=$((TESTS_PASSED + 1))
        echo -e "  ${GREEN}PASS${NC}: $msg"
    else
        TESTS_FAILED=$((TESTS_FAILED + 1))
        echo -e "  ${RED}FAIL${NC}: $msg (missing literal in $file: $needle)"
    fi
}

# =====================================================================
# title_prefix_filter(), mirroring champion-common.md's source (e): given a
# JSON array of candidate issues (each with .number, .state, .title) and a
# target epic number, keep only issues whose title genuinely STARTS WITH
# "[Epic #<num>] Phase " -- mirrors the shipped `select(.title |
# startswith(...))` jq filter, not a bare substring search.
# =====================================================================
title_prefix_filter() {
    local num="$1" candidates_json="$2" prefix
    prefix="[Epic #$num] Phase "
    printf '%s\n' "$candidates_json" \
        | jq -c --arg p "$prefix" '[.[] | select(.title | startswith($p))] | map({number, state})'
}

# Mirrors discover_epic_children's union: STRONG = unique(a ∪ b ∪ c ∪ ... ∪
# g), excluding the epic's own number. Only the sources under test are passed;
# upstream's (e) parent-marker source joins the same union (see the
# real-function dedupe check below).
union_strong() {
    local epic_num="$1" a="$2" b="$3" c="$4" g="$5"
    jq -s --argjson epic "$epic_num" \
        'add | map(select(.number != $epic)) | unique_by(.number)' \
        <(printf '%s' "$a") <(printf '%s' "$b") <(printf '%s' "$c") <(printf '%s' "$g")
}

echo "--- title_prefix_filter(): genuine prefix matches for the target epic ---"

candidates_5784=$(jq -n '[
  {number: 5785, state: "OPEN", title: "[Epic #5784] Phase 1: KiCad-oracle completion loop for pour nets + one completion verdict"},
  {number: 5786, state: "OPEN", title: "[Epic #5784] Phase 2: pose-based centerline search (Dubins heuristic) for coupled diff pairs"},
  {number: 5787, state: "CLOSED", title: "[Epic #5784] Phase 3: shared-referee runtime parity"},
  {number: 9999, state: "OPEN", title: "[Epic #1234] Phase 1: unrelated epic, must not match"},
  {number: 8888, state: "OPEN", title: "A random issue that mentions [Epic #5784] Phase 1 mid-sentence, not as a prefix"}
]')
result=$(title_prefix_filter 5784 "$candidates_5784")
assert_eq "3" "$(printf '%s\n' "$result" | jq 'length')" \
    "exactly the 3 genuinely-prefixed #5784 phase issues match (unrelated epic and mid-sentence mention excluded)"
assert_eq "true" "$(printf '%s\n' "$result" | jq '[.[].number] | sort == [5785,5786,5787]')" \
    "the matched numbers are exactly 5785, 5786, 5787"

echo
echo "--- title_prefix_filter(): the #5774 shape (a second real recurrence) ---"

candidates_5774=$(jq -n '[
  {number: 5775, state: "CLOSED", title: "[Epic #5774] Phase 1: changelog fragments + per-PR changelog check"},
  {number: 5776, state: "CLOSED", title: "[Epic #5774] Phase 2: changelog-driven release notes"},
  {number: 5777, state: "CLOSED", title: "[Epic #5774] Phase 3: auto-release cutover"}
]')
result_5774=$(title_prefix_filter 5774 "$candidates_5774")
assert_eq "3" "$(printf '%s\n' "$result_5774" | jq 'length')" \
    "all 3 of #5774's title-prefixed phase children are found"
assert_eq "3" "$(printf '%s\n' "$result_5774" | jq '[.[] | select(.state=="CLOSED")] | length')" \
    "all 3 are counted CLOSED (matches the real #5774 outcome)"

echo
echo "--- title_prefix_filter(): a mid-string mention is NOT a genuine prefix match ---"

mid_string_only=$(jq -n '[
  {number: 7001, state: "OPEN", title: "Follow-up to [Epic #5784] Phase 1 -- not itself a phase issue"}
]')
result_mid=$(title_prefix_filter 5784 "$mid_string_only")
assert_eq "0" "$(printf '%s\n' "$result_mid" | jq 'length')" \
    "a title that merely CONTAINS the phrase (not as a prefix) is excluded"

echo
echo "--- title_prefix_filter(): the trailing space after 'Phase' is required (no false match on 'Phaser'/'Phase2') ---"

near_miss=$(jq -n '[
  {number: 7002, state: "OPEN", title: "[Epic #5784] Phase2: no space before the phase number"},
  {number: 7003, state: "OPEN", title: "[Epic #5784] PhaseOut of scope work"}
]')
result_near=$(title_prefix_filter 5784 "$near_miss")
assert_eq "0" "$(printf '%s\n' "$result_near" | jq 'length')" \
    "titles missing the literal 'Phase ' (with trailing space) are excluded"

echo
echo "--- End-to-end #5784 shape: title-prefix is the ONLY source that finds the children (#5791) ---"

# Reproduces #5784's exact shape: no phase marker (a), no native sub-issues
# (b), no epic-body task-list entry (c), and bodies say "Part of #5784
# (Phase N)" rather than the literal "Epic #5784" phrase, so the pre-existing
# weak source (d) also finds nothing. Only source (e) -- title-prefix --
# contributes.
a='[]'   # no loom:epic-phase / phase-marker children
b='[]'   # no native GitHub sub-issues
c='[]'   # epic body has no "- [ ] #N" task list
g=$(title_prefix_filter 5784 "$candidates_5784")

strong=$(union_strong 5784 "$a" "$b" "$c" "$g")
open_count=$(printf '%s\n' "$strong" | jq '[.[] | select(.state=="OPEN")] | length')
closed_count=$(printf '%s\n' "$strong" | jq '[.[] | select(.state=="CLOSED")] | length')

assert_eq "2" "$open_count" \
    "STRONG_OPEN=2 for epic #5784 (issues 5785, 5786) with (a)/(b)/(c) all empty -- title-prefix alone supplies containment evidence"
assert_eq "1" "$closed_count" \
    "STRONG_CLOSED=1 for epic #5784 (issue 5787) -- so the epic is correctly classified as blocked-in-progress, not blocked-not-started"

echo
echo "--- Doc pins: champion-common.md ships source (g) and folds it into the STRONG union ---"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    '--search "\"[Epic #$num] Phase\" in:title"' \
    "discover_epic_children queries gh issue list for the title-prefix phrase"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    '--arg p "[Epic #$num] Phase "' \
    "the title-prefix source hands jq the literal prefix as a --arg (the list is fetched unfiltered, loom #10935)"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    'select(.title | startswith($p))' \
    "the title-prefix source verifies a genuine prefix via jq startswith, not a bare substring match"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    '<(printf '"'"'%s'"'"' "$e") <(printf '"'"'%s'"'"' "$g"))' \
    "the STRONG union includes source (g) alongside upstream's (a)/(b)/(c)/(e)"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    'srcs="$srcs,title-prefix"' \
    "EPIC_CHILD_SOURCES records \"title-prefix\" when source (g) contributes"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    '#5791' \
    "champion-common.md documents the #5791 title-prefix-source fix"

echo
echo "--- Doc pins: source lettering and incomplete-read handling ---"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    '# (g) title-prefix children' \
    "the title-prefix source is lettered (g) -- upstream 0.20.51 owns (e) parent-marker and (f) park-record"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    '|| { g_raw='"'"'[]'"'"'; EPIC_CHILD_DISCOVERY_COMPLETE=no; }' \
    "a failed title-prefix read marks discovery incomplete instead of reading as no children (loom #10935)"

assert_doc_contains "$CHAMPION_COMMON_MD" \
    'page_full "$g_raw" 200 && EPIC_CHILD_DISCOVERY_COMPLETE=no' \
    "a full title-prefix page marks discovery incomplete instead of truncating silently (loom #10935)"

echo
echo "--- Real-function check: the SHIPPED discover_epic_children, extracted and run against a stubbed gh ---"

# Same extraction and stubbing technique as upstream's
# test-champion-epic-child-discovery.sh (loom #10935): pull the function body
# out of champion-common.md's bash block and execute it, so the assertions
# below run the text an LLM instance actually reads -- not a hand-written
# mirror of it. Hermetic: the stub `gh` on PATH answers every call.
RF_TMP="$(mktemp -d)"; trap 'rm -rf "$RF_TMP"' EXIT
awk '/^discover_epic_children\(\) \{/{f=1} f{print} f&&/^\}/{exit}' "$CHAMPION_COMMON_MD" > "$RF_TMP/fn.sh"
[[ -s "$RF_TMP/fn.sh" ]] || { echo -e "  ${RED}FAIL${NC}: discover_epic_children not found in $CHAMPION_COMMON_MD"; exit 1; }

# Scenario knobs (env): TITLE_PAGE / PARENT_PAGE / WEAK_PAGE are the raw,
# UNFILTERED pages each `gh issue list` search returns; FAIL_TITLE=1 makes the
# title-prefix search fail; BIG_TITLE=1 returns a full 200-row page.
cat > "$RF_TMP/gh" <<'STUB'
#!/usr/bin/env bash
args="$*"; jqexpr=""; prev=""
for a in "$@"; do [[ "$prev" == "--jq" ]] && jqexpr="$a"; prev="$a"; done
emit() { if [[ -n "$jqexpr" ]]; then printf '%s' "$1" | jq -rc "$jqexpr"; else printf '%s' "$1"; fi; }
case "$1 $2" in
  "api repos/o/r/issues/"*) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
  "issue list")
    [[ -n "${FAIL_TITLE:-}" && "$args" == *'[Epic #5784] Phase'* ]] && { echo "rate limited" >&2; exit 1; }
    case "$args" in
      *'[Epic #5784] Phase'*)
        if [[ -n "${BIG_TITLE:-}" ]]; then
          emit "$(jq -nc '[range(200) | {number: (3000 + .), state: "CLOSED", title: "unrelated"}]')"
        else emit "${TITLE_PAGE:-[]}"; fi ;;
      *'loom:parent #5784'*) emit "${PARENT_PAGE:-[]}" ;;
      *'Epic #5784'*) emit "${WEAK_PAGE:-[]}" ;;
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

title_page=$(jq -n '[
  {number: 5785, state: "OPEN",   title: "[Epic #5784] Phase 1: KiCad-oracle completion loop for pour nets + one completion verdict"},
  {number: 5786, state: "OPEN",   title: "[Epic #5784] Phase 2: pose-based centerline search (Dubins heuristic) for coupled diff pairs"},
  {number: 5787, state: "CLOSED", title: "[Epic #5784] Phase 3: shared-referee runtime parity"},
  {number: 9999, state: "OPEN",   title: "[Epic #1234] Phase 1: unrelated epic, must not match"},
  {number: 8888, state: "OPEN",   title: "A random issue that mentions [Epic #5784] Phase 1 mid-sentence, not as a prefix"}
]')

echo "--- the #5784 shape through the shipped function: title-prefix alone supplies the children ---"
IFS='|' read -r s_open s_closed w_open w_closed srcs complete <<<"$(run_discover TITLE_PAGE="$title_page")"
assert_eq "2" "$s_open" "STRONG_OPEN=2 (#5785, #5786) with every other source returning nothing"
assert_eq "1" "$s_closed" "STRONG_CLOSED=1 (#5787) -- so the epic is blocked-in-progress, never blocked-not-started"
assert_eq "title-prefix" "$srcs" "EPIC_CHILD_SOURCES names title-prefix as the only contributing source"
assert_eq "yes" "$complete" "every source read succeeded, so EPIC_CHILD_DISCOVERY_COMPLETE=yes"

echo
echo "--- boundaries through the shipped function: another epic's phase issue and a mid-title mention are excluded ---"
assert_eq "2 1" "$s_open $s_closed" \
    "the raw page held #9999 ([Epic #1234]) and #8888 (mid-title mention); the shipped jq startswith kept exactly 5785/5786/5787"

echo
echo "--- dedupe through the shipped function: a child found by BOTH parent-marker (e) and title-prefix (g) counts once ---"
parent_page='[{"number":5785,"state":"OPEN","body":"<!-- loom:parent #5784 -->"},{"number":104,"state":"OPEN","body":"<!-- loom:parent #57840 -->"}]'
IFS='|' read -r s_open s_closed _ _ srcs complete <<<"$(run_discover TITLE_PAGE="$title_page" PARENT_PAGE="$parent_page")"
assert_eq "2" "$s_open" "#5785 is on both the source (e) and the source (g) page and is still counted once; #104 (parent #57840) matches neither"
assert_eq "1" "$s_closed" "STRONG_CLOSED is unchanged by the overlapping source"
assert_eq "parent-marker,title-prefix" "$srcs" "EPIC_CHILD_SOURCES lists both contributing sources"
assert_eq "yes" "$complete" "discovery stays complete"

echo
echo "--- grading through the shipped function: a title-prefix child is STRONG and is not double-counted as weak ---"
weak_page='[{"number":5787,"state":"CLOSED"},{"number":7000,"state":"CLOSED"}]'
IFS='|' read -r s_open s_closed w_open w_closed srcs _ <<<"$(run_discover TITLE_PAGE="$title_page" WEAK_PAGE="$weak_page")"
assert_eq "2 1" "$s_open $s_closed" "the strong counts are unchanged by a prose-reference page"
assert_eq "0" "$w_open" "no weak child is open"
assert_eq "1" "$w_closed" "only #7000 is weak: #5787 is already strong (title-prefix) and is excluded from the weak set"
assert_eq "title-prefix,prose-reference" "$srcs" "EPIC_CHILD_SOURCES lists both contributing sources"

echo
echo "--- incomplete reads through the shipped function: a failed or truncated title-prefix page is never read as no children ---"
IFS='|' read -r s_open s_closed _ _ srcs complete <<<"$(run_discover FAIL_TITLE=1 TITLE_PAGE="$title_page")"
assert_eq "no" "$complete" "a failed title-prefix search sets EPIC_CHILD_DISCOVERY_COMPLETE=no"
assert_eq "0 0" "$s_open $s_closed" "the counts are a lower bound (0 0) -- champion-epic.md Step 0a refuses them as a completion candidate because the flag is no"
assert_eq "" "$srcs" "no source is named as contributing when its read failed"
IFS='|' read -r _ _ _ _ _ complete <<<"$(run_discover BIG_TITLE=1)"
assert_eq "no" "$complete" "a full 200-row title-prefix page sets EPIC_CHILD_DISCOVERY_COMPLETE=no instead of truncating silently"

echo
echo "Results: $TESTS_PASSED/$TESTS_RUN passed, $TESTS_FAILED failed"
[[ $TESTS_FAILED -eq 0 ]] || exit 1
