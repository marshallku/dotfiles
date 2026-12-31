#!/bin/bash

# Commit message prefix conventions (ENFORCED — see style check below):
#   Verb-style:   Add, Remove, Move, Improve, Pass, Verify, Modify, Allow, Bump, Fix, Implement, Make, Update, Use
#   Conventional: feat:, fix:, test:, chore:, doc:
#   ~/docs ledger: ingest:, promote:, adr:, lint:, journal:, topic:, repo:
# The subject line must start with one of the above. Mismatches are rejected.

if [[ -z "$1" ]]; then
    echo "Usage: $0 <commit message>"
    exit 1
fi

msg="$1"

# Reject co-author / AI attribution lines — defense-in-depth alongside the
# Claude commit-policy-gate hook and the global git commit-msg hook (same regex).
if printf '%s' "$msg" | grep -qiE '^[^[:alnum:]]*(Co-Authored-By[[:space:]]*:|Generated with \[?Claude)'; then
    echo "Error: commit message contains a co-author / attribution line." >&2
    echo "       Remove the 'Co-Authored-By: ...' / 'Generated with Claude Code' line and try again." >&2
    exit 1
fi

# Enforce commit subject style. Either verb-style (capitalized imperative from
# the documented list) or conventional prefix (lowercase type + colon). Both
# require a space/content after, so single-word messages like "Add" fail too.
subject=$(printf '%s' "$msg" | head -n1)
verb_re='^(Add|Remove|Move|Improve|Pass|Verify|Modify|Allow|Bump|Fix|Implement|Make|Update|Use) .+'
conv_re='^(feat|fix|test|chore|doc|ingest|promote|adr|lint|journal|topic|repo): .+'
if ! printf '%s' "$subject" | grep -qE "$verb_re" \
    && ! printf '%s' "$subject" | grep -qE "$conv_re"; then
    {
        echo "Error: commit subject does not follow an accepted style."
        echo "       Got: $subject"
        echo ""
        echo "  Use one of:"
        echo "    Verb-style:   <Verb> <subject>"
        echo "                  Verbs: Add, Remove, Move, Improve, Pass, Verify, Modify,"
        echo "                         Allow, Bump, Fix, Implement, Make, Update, Use"
        echo "    Conventional: <type>: <subject>"
        echo "                  Types: feat, fix, test, chore, doc"
        echo "    ~/docs ledger: <prefix>: <subject>"
        echo "                  Prefixes: ingest, promote, adr, lint, journal, topic, repo"
    } >&2
    exit 1
fi

branch=$(git symbolic-ref --short HEAD 2>/dev/null)
if [[ -z "$branch" ]]; then
    echo "Error: not on a branch"
    exit 1
fi

# Refuse to commit cross-review / codex-plan brief files left in the
# working tree. They belong in /tmp.
#
# Scope: untracked (--others) + modified-tracked (--modified) only.
# NOT --cached: that lists every tracked file, so a single legitimately
# committed brief.md (e.g. ~/docs missions/<id>/brief.md) would block every
# future commit in that repo forever. The guard targets strays in the working
# tree, which are by definition untracked or freshly modified.
toplevel=$(git rev-parse --show-toplevel 2>/dev/null)
if [[ -z "$toplevel" ]]; then
    echo "Error: not inside a git repository" >&2
    exit 1
fi

bad_brief=""
while IFS= read -r f; do
    case "$f" in
        missions/*|*/missions/*)
            # Intentional mission brief files live under missions/ and are meant
            # to be committed — exempt them from the transient-brief guard below.
            ;;
        BRIEF*.md|*/BRIEF*.md|brief.md|*/brief.md|codex-brief*|*/codex-brief*|cross-review-brief*|*/cross-review-brief*)
            bad_brief="${bad_brief}${bad_brief:+, }$f"
            ;;
    esac
done < <(cd "$toplevel" && git ls-files --others --exclude-standard --modified 2>/dev/null)

if [[ -n "$bad_brief" ]]; then
    echo "Error: brief / codex-brief files in working tree: $bad_brief" >&2
    echo "       Move them to /tmp first:  mv <file> /tmp/" >&2
    echo "       (or  git rm --cached <file>  if already tracked)" >&2
    exit 1
fi

# save.sh commits the INDEX only — it deliberately does not stage anything.
# `git add -A` used to run here, which quietly swept unrelated working-tree
# files (scratch edits, .bak files, half-finished work) into commits. Staging
# is the caller's decision; this script's job is the commit message policy and
# the atomic commit+push.
if git diff --cached --quiet; then
    {
        echo "Error: nothing staged — save.sh commits the index only."
        echo "       Stage what belongs in this commit first:"
        echo "         git add <paths>      # or: git add -A  (if you really mean everything)"
    } >&2
    exit 1
fi

git commit -m "$msg" && git push -u origin "$branch"
git_rc=$?

# Staging is now explicit, so leftovers are easy to miss. Say what was left out.
if [[ $git_rc -eq 0 ]]; then
    leftover=$(cd "$toplevel" && git status --porcelain --untracked-files=normal 2>/dev/null | grep -c .)
    if [[ ${leftover:-0} -gt 0 ]]; then
        echo "[save.sh] note: $leftover path(s) still uncommitted in the working tree" >&2
    fi
    # Ledger of successful saves, keyed by the Claude Code session that ran them, so a hook can
    # tell "this session committed a work unit" without guessing from transcripts
    # (hooks/session-size.sh). Best-effort; bash 3.2 safe (macOS /bin/bash).
    if command -v jq >/dev/null 2>&1 && mkdir -p "$HOME/.claude/state" 2>/dev/null; then
        jq -cn --arg ts "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" --arg session "${CLAUDE_CODE_SESSION_ID:-}" \
            --arg repo "$toplevel" --arg branch "$branch" --arg sha "$(git rev-parse HEAD 2>/dev/null)" \
            '{ts:$ts, session:$session, repo:$repo, branch:$branch, sha:$sha}' \
            >> "$HOME/.claude/state/save-ledger.jsonl" 2>/dev/null || true
    fi
    landed=$(python3 "$HOME/.claude/scripts/worktrees.py" landed --repo "$toplevel" 2>/dev/null)
    if [[ -n "$landed" ]]; then
        {
            echo "[save.sh] note: the work in these worktrees looks landed:"
            printf '%s\n' "$landed" | sed 's/^/    /'
            echo "    If one is yours and nothing more is coming there: python3 ~/.claude/scripts/worktrees.py done <path>"
            echo "    Leave it if you will go on in it, or if another session made it."
        } >&2
    fi
fi

exit $git_rc
