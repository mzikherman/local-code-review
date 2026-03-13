#!/usr/bin/env python3
"""lcr - Local Code Review tool.

Fresh-eyes code review for your local branches using Claude.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml


def load_config() -> dict:
    """Load config from ~/.local-code-review/config.yaml with defaults."""
    defaults = {
        "model": "claude-opus-4-6",
        "base_branch_candidates": ["main", "master"],
        "loop": {"max_passes": 3, "stop_on": "APPROVE"},
        "review_dir": ".claude/reviews",
        "timeout": 600,
        "pr": {
            "auto_checkout": True,
            "max_diff_chars": 100000,
            "fetch_linked_issues": True,
        },
    }
    config_path = Path.home() / ".local-code-review" / "config.yaml"
    if config_path.exists():
        with open(config_path) as f:
            user_config = yaml.safe_load(f) or {}
        # Merge (shallow for top-level, deep for nested dicts)
        for k, v in user_config.items():
            if k in ("loop", "pr") and isinstance(v, dict):
                defaults[k].update(v)
            else:
                defaults[k] = v
    return defaults


def get_repo_root() -> Path:
    """Get the git repository root directory."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print("Error: not inside a git repository.", file=sys.stderr)
        sys.exit(1)
    return Path(result.stdout.strip())


def get_current_branch() -> str:
    """Get the current git branch name."""
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print("Error: could not determine current branch.", file=sys.stderr)
        sys.exit(1)
    return result.stdout.strip()


def detect_base_branch(candidates: list[str]) -> str:
    """Detect which base branch exists in the repo."""
    for candidate in candidates:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", candidate],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            return candidate
    print(
        f"Error: no base branch found. Tried: {', '.join(candidates)}",
        file=sys.stderr,
    )
    sys.exit(1)


def sanitize_branch_name(branch: str) -> str:
    """Sanitize branch name for use in filenames."""
    return re.sub(r'[^a-zA-Z0-9_-]', '_', branch)


def ensure_review_dir(repo_root: Path, review_dir_name: str) -> Path:
    """Create the review directory and warn if not gitignored."""
    review_dir = repo_root / review_dir_name
    review_dir.mkdir(parents=True, exist_ok=True)

    # Check if .claude/reviews is in .gitignore
    gitignore_path = repo_root / ".gitignore"
    pattern_to_check = review_dir_name
    is_ignored = False
    if gitignore_path.exists():
        content = gitignore_path.read_text()
        # Check common patterns that would cover the review dir
        for pattern in [pattern_to_check, ".claude/", ".claude/reviews/", ".claude/reviews"]:
            if pattern in content:
                is_ignored = True
                break
    if not is_ignored:
        print(
            f"Warning: '{review_dir_name}' is not in .gitignore. "
            f"Consider adding it to avoid committing reviews.",
            file=sys.stderr,
        )
    return review_dir


def get_latest_review(review_dir: Path, pattern: str = "*.md") -> str | None:
    """Get the content of the most recent review file matching pattern."""
    reviews = sorted(review_dir.glob(pattern))
    if not reviews:
        return None
    return reviews[-1].read_text()


def get_latest_review_path(review_dir: Path, pattern: str = "*.md") -> Path | None:
    """Get the path of the most recent review file matching pattern."""
    reviews = sorted(review_dir.glob(pattern))
    if not reviews:
        return None
    return reviews[-1]


def strip_preamble(text: str) -> str:
    """Strip any preamble before the actual review content."""
    for marker in ["### Summary", "## Summary", "**Summary**", "# Summary"]:
        if marker in text:
            idx = text.find(marker)
            if idx > 0:
                text = text[idx:]
            break
    return text


# ANSI escape codes
_BOLD = "\033[1m"
_DIM = "\033[2m"
_RED = "\033[31m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_CYAN = "\033[36m"
_MAGENTA = "\033[35m"
_RESET = "\033[0m"


def render_markdown(text: str) -> str:
    """Convert markdown to ANSI-styled terminal output."""
    lines = text.split("\n")
    result = []
    in_code_block = False

    for line in lines:
        # Code blocks — dim, no other processing
        if line.startswith("```"):
            in_code_block = not in_code_block
            result.append(f"{_DIM}{'─' * 40}{_RESET}" if not in_code_block else f"{_DIM}{'─' * 40}")
            continue
        if in_code_block:
            result.append(f"{_DIM}{line}{_RESET}")
            continue

        # Headers
        if line.startswith("### "):
            result.append(f"{_BOLD}{_CYAN}{line[4:]}{_RESET}")
            continue
        if line.startswith("## "):
            result.append(f"\n{_BOLD}{_MAGENTA}{line[3:]}{_RESET}")
            continue
        if line.startswith("# "):
            result.append(f"\n{_BOLD}{_MAGENTA}{line[2:]}{_RESET}")
            continue

        # Inline bold **text**
        line = re.sub(r"\*\*(.+?)\*\*", rf"{_BOLD}\1{_RESET}", line)
        # Inline italic *text*
        line = re.sub(r"\*(.+?)\*", rf"{_DIM}\1{_RESET}", line)
        # Inline code `text`
        line = re.sub(r"`([^`]+)`", rf"{_DIM}\1{_RESET}", line)

        # Colored bullets for severity indicators
        if line.strip().startswith("- ") or line.strip().startswith("* "):
            upper = line.upper()
            if any(kw in upper for kw in ["BLOCKING", "🔴", "[B-"]):
                line = f"{_RED}{line}{_RESET}"
            elif any(kw in upper for kw in ["IMPORTANT", "REQUIRED", "🟡", "[R-"]):
                line = f"{_YELLOW}{line}{_RESET}"
            elif any(kw in upper for kw in ["SUGGESTION", "🟢", "[S-"]):
                line = f"{_GREEN}{line}{_RESET}"

        result.append(line)

    return "\n".join(result)


def extract_verdict(review_text: str) -> str | None:
    """Extract the verdict from a review."""
    # Look for verdict section and extract the token
    match = re.search(
        r"###?\s*Verdict.*?\n.*?\b(APPROVE|REQUEST_CHANGES|NEEDS_DISCUSSION)\b",
        review_text,
        re.IGNORECASE | re.DOTALL,
    )
    if match:
        return match.group(1).upper()
    # Fallback: look for bold verdict tokens anywhere
    for token in ["APPROVE", "REQUEST_CHANGES", "NEEDS_DISCUSSION"]:
        if token in review_text.upper():
            return token
    return None


def fetch_pr_metadata(pr_ref: str) -> dict | None:
    """Fetch PR metadata via gh CLI. Returns parsed JSON or None on failure."""
    fields = "number,title,body,comments,reviews,headRefName,baseRefName,files,additions,deletions,state,author,labels,url"
    result = subprocess.run(
        ["gh", "pr", "view", str(pr_ref), "--json", fields],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"Error fetching PR {pr_ref}: {result.stderr.strip()}", file=sys.stderr)
        return None
    return json.loads(result.stdout)


def fetch_pr_diff(pr_ref: str, max_chars: int = 100000) -> str | None:
    """Fetch PR diff via gh CLI. Truncates if too large."""
    result = subprocess.run(
        ["gh", "pr", "diff", str(pr_ref)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"Error fetching PR diff: {result.stderr.strip()}", file=sys.stderr)
        return None
    diff = result.stdout
    if len(diff) > max_chars:
        diff = diff[:max_chars] + f"\n\n... [diff truncated at {max_chars} characters] ..."
    return diff


def extract_issue_refs(body: str) -> list[int]:
    """Extract issue numbers from PR body (Fixes #N, Closes #N, Resolves #N, etc.)."""
    if not body:
        return []
    pattern = r"(?:fix(?:es)?|close[sd]?|resolve[sd]?)\s+#(\d+)"
    return [int(m) for m in re.findall(pattern, body, re.IGNORECASE)]


def fetch_issue(issue_number: int) -> dict | None:
    """Fetch issue metadata via gh CLI."""
    result = subprocess.run(
        ["gh", "issue", "view", str(issue_number), "--json", "number,title,body,state,labels"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    return json.loads(result.stdout)


def checkout_pr(pr_ref: str) -> bool:
    """Check out a PR branch locally. Returns True on success."""
    result = subprocess.run(
        ["gh", "pr", "checkout", str(pr_ref)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(f"Error checking out PR {pr_ref}: {result.stderr.strip()}", file=sys.stderr)
        return False
    return True


def assemble_pr_context(
    metadata: dict,
    issues: list[dict],
    focus: str | None = None,
) -> str:
    """Build structured XML-tagged context string from PR data.

    Does NOT include the diff — Claude should run git diff itself to avoid
    anchoring on pre-assembled context instead of reading full source files.
    """
    parts = []

    # PR metadata
    author = metadata.get("author", {}).get("login", "unknown")
    labels = ", ".join(l.get("name", "") for l in metadata.get("labels", []))
    files = metadata.get("files", [])
    file_list = "\n".join(f"  - {f.get('path', '')} (+{f.get('additions', 0)}, -{f.get('deletions', 0)})" for f in files)

    parts.append(f"""<pr_metadata>
PR #{metadata.get('number', '?')}: {metadata.get('title', 'Untitled')}
Author: {author}
State: {metadata.get('state', 'unknown')}
Base: {metadata.get('baseRefName', '?')} ← Head: {metadata.get('headRefName', '?')}
Labels: {labels or 'none'}
Additions: {metadata.get('additions', 0)}, Deletions: {metadata.get('deletions', 0)}

Description:
{metadata.get('body', '(no description)')}

Changed files:
{file_list}
</pr_metadata>""")

    # PR comments
    comments = metadata.get("comments", [])
    if comments:
        comment_text = "\n\n".join(
            f"**{c.get('author', {}).get('login', '?')}** ({c.get('createdAt', '')}):\n{c.get('body', '')}"
            for c in comments
        )
        parts.append(f"<pr_comments>\n{comment_text}\n</pr_comments>")

    # PR reviews
    reviews = metadata.get("reviews", [])
    if reviews:
        review_text = "\n\n".join(
            f"**{r.get('author', {}).get('login', '?')}** — {r.get('state', '')}:\n{r.get('body', '')}"
            for r in reviews
        )
        parts.append(f"<pr_reviews>\n{review_text}\n</pr_reviews>")

    # Linked issues
    if issues:
        issue_text = "\n\n".join(
            f"Issue #{iss.get('number', '?')}: {iss.get('title', '')}\n"
            f"State: {iss.get('state', '')}\n{iss.get('body', '')}"
            for iss in issues
        )
        parts.append(f"<linked_issues>\n{issue_text}\n</linked_issues>")

    # Focus area
    if focus:
        parts.append(f"<focus_area>\n{focus}\n</focus_area>")

    return "\n\n".join(parts)


def load_skill_template(skill_name: str = "local-review") -> tuple[str, list[str]] | None:
    """Read a skill from ~/.claude/commands/<name>.md, parse frontmatter.

    Returns (prompt_body, allowed_tools) or None if file not found.
    """
    skill_path = Path.home() / ".claude" / "commands" / f"{skill_name}.md"
    if not skill_path.exists():
        print(f"Error: skill file not found at {skill_path}", file=sys.stderr)
        return None
    content = skill_path.read_text()

    # Parse YAML frontmatter
    if content.startswith("---"):
        end = content.find("---", 3)
        if end != -1:
            frontmatter = yaml.safe_load(content[3:end]) or {}
            body = content[end + 3:].strip()
            allowed_tools = frontmatter.get("allowed-tools", [])
            return body, allowed_tools

    # No frontmatter — return full content with empty tools
    return content, []


def build_skill_prompt(skill_body: str, arguments: str) -> str:
    """Substitute $ARGUMENTS in the skill template."""
    return skill_body.replace("$ARGUMENTS", arguments)


@dataclass
class ClaudeResult:
    text: str
    cost_usd: float
    duration_ms: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


def run_claude(prompt: str, cwd: Path, config: dict, allow_permissions: bool = False,
               allowed_tools: list[str] | None = None) -> ClaudeResult | None:
    """Run claude CLI with the given prompt. Handles Ctrl+C by killing the child."""
    cmd = ["claude"]
    if not allow_permissions:
        cmd.append("--dangerously-skip-permissions")
    if allowed_tools:
        for tool in allowed_tools:
            cmd.extend(["--allowedTools", tool])
    cmd.extend(["--model", config["model"], "--output-format", "json", "-p", prompt])

    # Strip CLAUDECODE env var to allow invocation from within Claude Code
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            env=env,
        )
        stdout, stderr = proc.communicate(timeout=config["timeout"])
        if proc.returncode != 0:
            print(f"Claude CLI failed (exit {proc.returncode}):", file=sys.stderr)
            if stderr:
                print(stderr, file=sys.stderr)
            return None

        # Parse JSON output for text + cost info
        try:
            data = json.loads(stdout)
            text = data.get("result", "").strip()
            cost_usd = data.get("total_cost_usd") or 0.0
            duration_ms = data.get("duration_ms") or 0
            usage = data.get("usage") or {}
            cache_read = usage.get("cache_read_input_tokens", 0)
            cache_create = usage.get("cache_creation_input_tokens", 0)
            input_tokens = usage.get("input_tokens", 0) + cache_read + cache_create
            return ClaudeResult(
                text=text,
                cost_usd=cost_usd,
                duration_ms=duration_ms,
                input_tokens=input_tokens,
                output_tokens=usage.get("output_tokens", 0),
                cache_read_tokens=cache_read,
                cache_creation_tokens=cache_create,
            )
        except (json.JSONDecodeError, KeyError):
            # Fallback: treat stdout as plain text
            return ClaudeResult(
                text=stdout.strip(),
                cost_usd=0.0,
                duration_ms=0,
                input_tokens=0,
                output_tokens=0,
            )
    except KeyboardInterrupt:
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        raise
    except subprocess.TimeoutExpired:
        if proc:
            proc.kill()
            proc.wait()
        print(f"Claude CLI timed out after {config['timeout']}s.", file=sys.stderr)
        return None
    except FileNotFoundError:
        print("Error: 'claude' CLI not found. Is it installed and on PATH?", file=sys.stderr)
        sys.exit(1)


def format_cost(result: ClaudeResult) -> str:
    """Format cost info for display."""
    duration_s = result.duration_ms / 1000
    minutes = int(duration_s // 60)
    seconds = int(duration_s % 60)
    time_str = f"{minutes}m{seconds}s" if minutes else f"{seconds}s"
    # Show cache breakdown if caching was used
    cached = result.cache_read_tokens + result.cache_creation_tokens
    if cached:
        non_cached = result.input_tokens - cached
        token_str = (
            f"Tokens: {result.input_tokens:,} in "
            f"({non_cached:,} new + {result.cache_read_tokens:,} cache-read"
        )
        if result.cache_creation_tokens:
            token_str += f" + {result.cache_creation_tokens:,} cache-write"
        token_str += f") / {result.output_tokens:,} out"
    else:
        token_str = f"Tokens: {result.input_tokens:,} in / {result.output_tokens:,} out"
    return (
        f"Cost: ${result.cost_usd:.4f} | "
        f"{token_str} | "
        f"Duration: {time_str}"
    )


def build_review_prompt(
    branch: str,
    base_branch: str,
    pass_number: int = 1,
    previous_review: str | None = None,
) -> str:
    """Build the review prompt adapted from pr-review-assistant."""
    previous_review_section = ""
    if previous_review and pass_number > 1:
        previous_review_section = f"""
## Previous Review (Pass {pass_number - 1})
The following review was done on a previous pass. Check whether the issues
identified have been addressed, and note any new issues introduced by the fixes.

<previous_review>
{previous_review}
</previous_review>
"""

    return f"""You are a senior staff engineer conducting a code review.
You have access to the full codebase. You are on branch `{branch}`.

## Context
- Branch: {branch} (target: {base_branch})
- Review Pass: {pass_number}
{previous_review_section}
## Your Task
1. Run `git diff {base_branch}...HEAD` to see ALL changes on this branch
2. Run `git log {base_branch}..HEAD --oneline` to understand commit history
3. Read the full source files around each change — not just the diff hunks. Bugs often lurk in interactions between changed code and surrounding context.
4. Check if tests exist for the changed code
5. If a CLAUDE.md or AGENTS.md exists in the repo root, read it to understand
   project conventions, then verify the changes conform to them
6. Assume edge cases will occur. Check error paths, null handling, resource cleanup, and security boundaries.
7. Provide a thorough code review

## Review Format

### Summary
2-3 sentences on what this branch does.

### Issues Found
Organize by priority:
- BLOCKING: Must fix (bugs, security issues, broken functionality)
- IMPORTANT: Should fix (performance problems, missing error handling, test gaps)
- SUGGESTION: Nice to have (code style, minor improvements)

For each issue, include the file path and line number when relevant.

If the code looks good, say so! Not every branch has problems.

### Areas Reviewed
Briefly note any concerns in these areas (skip if nothing notable):
- Architecture & Design
- Bugs & Edge Cases
- Performance (N+1 queries, unnecessary computation, memory issues)
- Security
- Testing
- Conventions (conformance to CLAUDE.md / AGENTS.md if present)

### Questions
List anything unclear that needs clarification.

### Verdict
One of:
- **APPROVE**: Good to merge (possibly with minor suggestions)
- **REQUEST_CHANGES**: Has blocking or important issues that must be addressed
- **NEEDS_DISCUSSION**: Requires clarification or team input on approach

---
Be constructive and explain your reasoning. Focus on substantive issues, not style nitpicks.

IMPORTANT: Start your response with "### Summary" immediately. Do not include any preamble, thinking, or commentary like "Let me review this" or "I'll analyze the code". Just output the review starting with the Summary section."""


def build_improve_prompt(review_text: str) -> str:
    """Build the improve prompt from a review."""
    return f"""You are a senior engineer fixing code review feedback.

## Review to Address
<review>
{review_text}
</review>

## Your Task
Address the BLOCKING and IMPORTANT issues identified in the review above.
For each fix:
1. Read the relevant file to understand context
2. Make the fix
3. Update tests if needed
4. Run relevant test/lint commands to verify your changes

Follow CLAUDE.md / AGENTS.md conventions if present in the repo root.

Do NOT fix SUGGESTION-level issues unless they are trivial one-liners.

When done, provide a brief summary of what you changed, in this format:

### Fixes Applied
- [file:line] Description of fix

### Not Addressed
- Any issues you intentionally skipped and why

IMPORTANT: Start your response with "### Fixes Applied" immediately. Do not include preamble."""


def cmd_review(args: argparse.Namespace, config: dict) -> int:
    """Execute the review command."""
    repo_root = get_repo_root()
    pr_config = config.get("pr", {})
    use_skill = getattr(args, "skill", False)
    use_critical = getattr(args, "critical_review_skill", False)

    # --- PR mode ---
    if args.pr is not None:
        return _review_pr(args, config, repo_root, pr_config, use_skill, use_critical)

    # --- Branch mode (original flow) ---
    branch = get_current_branch()
    base_branch = args.base or detect_base_branch(config["base_branch_candidates"])

    if branch == base_branch:
        print(f"Error: currently on base branch '{base_branch}'. Check out a feature branch first.", file=sys.stderr)
        return 1

    review_dir = ensure_review_dir(repo_root, config["review_dir"])

    # Pass number: default to 1 for standalone reviews, only auto-increment in loop mode
    pass_number = args.pass_number if args.pass_number else 1
    safe_branch = sanitize_branch_name(branch)
    if use_critical:
        mode_tag = "critical"
    elif use_skill:
        mode_tag = "skill"
    else:
        mode_tag = "inline"

    # Get previous review for pass 2+ (scoped to this branch + mode)
    previous_review = None
    if pass_number > 1:
        review_pattern = f"*_{safe_branch}_{mode_tag}_pass*.md"
        previous_review = get_latest_review(review_dir, pattern=review_pattern)

    if use_critical:
        prompt, allowed_tools = _build_critical_review(branch, base_branch)
        if prompt is None:
            return 1
    elif use_skill:
        # Use the /local-review skill for branch review
        branch_arg = f"Branch `{branch}` against `{base_branch}` (pass {pass_number})"
        if getattr(args, "focus", None):
            branch_arg += f"\nFocus area: {args.focus}"
        prompt, allowed_tools = _build_skill_review(branch_arg)
        if prompt is None:
            return 1
    else:
        prompt = build_review_prompt(branch, base_branch, pass_number, previous_review)
        allowed_tools = None

    print(f"Reviewing {branch} against {base_branch} (pass {pass_number})...")
    print(f"Model: {config['model']}")
    if use_critical:
        print("Using: /critical-code-review skill")
    elif use_skill:
        print("Using: /local-review skill")
    print()

    result = run_claude(prompt, repo_root, config, allowed_tools=allowed_tools)
    if result is None:
        return 1

    review_text = strip_preamble(result.text)
    verdict = extract_verdict(review_text)

    # Save review
    review_dir = ensure_review_dir(repo_root, config["review_dir"])
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{timestamp}_{safe_branch}_{mode_tag}_pass{pass_number}.md"
    output_path = Path(args.output) if getattr(args, "output", None) else review_dir / filename
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(review_text)

    # Print review
    print(render_markdown(review_text))
    print()
    print(f"Verdict: {verdict or 'UNKNOWN'}")
    print(format_cost(result))
    print(f"Review saved: {output_path}")

    return 0


def _build_skill_review(arguments: str, skill_name: str = "local-review") -> tuple[str, list[str]] | tuple[None, None]:
    """Load skill template and build prompt. Returns (prompt, allowed_tools) or (None, None)."""
    result = load_skill_template(skill_name)
    if result is None:
        return None, None
    skill_body, allowed_tools = result
    prompt = build_skill_prompt(skill_body, arguments)
    return prompt, allowed_tools


def _build_critical_review(branch: str, base_branch: str, context_file: str | None = None) -> tuple[str, list[str]] | tuple[None, None]:
    """Build a prompt using critical-code-review.md with context-gathering instructions.

    The critical-code-review skill is designed for interactive sessions and lacks
    context-gathering instructions, so we prepend them. We also note that we're
    running as a subagent (to skip Next Steps) and standardize verdict tokens.
    """
    result = load_skill_template("critical-code-review")
    if result is None:
        return None, None
    skill_body, allowed_tools = result

    # Prepend context-gathering instructions
    context_section = ""
    if context_file:
        context_section = (
            f"PR metadata and comments are in {context_file}. Read that file for PR context.\n"
        )

    preamble = f"""## Context
You have access to the full codebase. You are on branch `{branch}`.
- Branch: {branch} (target: {base_branch})

## Gather Context First
1. Run `git diff {base_branch}...HEAD` to see ALL changes on this branch
2. Run `git log {base_branch}..HEAD --oneline` to understand commit history
3. Read the full source files around each change — not just the diff hunks
4. If a CLAUDE.md or AGENTS.md exists in the repo root, read it for project conventions
{context_section}
Now conduct your review using the methodology below.

NOTE: You are operating as a subagent for a CLI tool. Do not include Next Steps.
Use these exact verdict tokens: APPROVE, REQUEST_CHANGES, or NEEDS_DISCUSSION.

---

"""
    prompt = preamble + skill_body
    return prompt, allowed_tools


def _review_pr(args: argparse.Namespace, config: dict, repo_root: Path,
               pr_config: dict, use_skill: bool, use_critical: bool = False) -> int:
    """Handle PR review mode."""
    pr_ref = args.pr
    max_diff_chars = pr_config.get("max_diff_chars", 100000)
    auto_checkout = pr_config.get("auto_checkout", True)
    fetch_issues = pr_config.get("fetch_linked_issues", True)

    # 1. Fetch PR metadata
    print(f"Fetching PR {pr_ref} metadata...")
    metadata = fetch_pr_metadata(pr_ref)
    if metadata is None:
        return 1

    pr_title = metadata.get("title", "Untitled")
    pr_number = metadata.get("number", pr_ref)
    print(f"PR #{pr_number}: {pr_title}")

    # 2. Checkout PR branch (unless --no-checkout)
    if not getattr(args, "no_checkout", False) and auto_checkout:
        print(f"Checking out PR #{pr_number}...")
        if not checkout_pr(pr_ref):
            return 1

    # 3. Validate diff exists (we don't pass it to Claude — it runs git diff itself)
    diff = fetch_pr_diff(pr_ref, max_chars=max_diff_chars)
    if diff is None:
        return 1

    # 4. Extract and fetch linked issues
    issues = []
    if fetch_issues:
        issue_refs = extract_issue_refs(metadata.get("body", ""))
        for issue_num in issue_refs:
            print(f"Fetching linked issue #{issue_num}...")
            issue_data = fetch_issue(issue_num)
            if issue_data:
                issues.append(issue_data)

    # 5. Assemble context (metadata, comments, issues — NOT the diff)
    focus = getattr(args, "focus", None)
    context = assemble_pr_context(metadata, issues, focus=focus)

    # 6. Write context to temp file
    tmp = tempfile.NamedTemporaryFile(
        mode="w", prefix="lcr_context_", suffix=".md",
        dir="/tmp", delete=False,
    )
    tmp.write(context)
    tmp.close()
    context_path = tmp.name

    try:
        # 7. Build prompt
        base_branch = metadata.get("baseRefName", "main")
        branch = get_current_branch()
        if use_critical:
            prompt, allowed_tools = _build_critical_review(branch, base_branch, context_file=context_path)
            if prompt is None:
                return 1
        elif use_skill:
            arguments = (
                f"PR #{pr_number}. PR metadata and comments are in {context_path}. "
                f"Use `git diff {base_branch}...HEAD` to see the changes. "
                f"Read the full source files around each change."
            )
            if focus:
                arguments += f"\nFocus area: {focus}"
            prompt, allowed_tools = _build_skill_review(arguments)
            if prompt is None:
                return 1
        else:
            # Use inline prompt with PR context embedded
            prompt = build_review_prompt(branch, base_branch, pass_number=1)
            prompt += (
                f"\n\n## PR Context\nPR metadata and comments are in {context_path}. "
                f"Read that file for PR context (description, comments, linked issues), "
                f"then use `git diff {base_branch}...HEAD` to see the actual changes."
            )
            allowed_tools = None

        print(f"Model: {config['model']}")
        if use_critical:
            print("Using: /critical-code-review skill")
        elif use_skill:
            print("Using: /local-review skill")
        print()

        # 8. Run Claude
        result = run_claude(prompt, repo_root, config, allowed_tools=allowed_tools)
        if result is None:
            return 1

        review_text = strip_preamble(result.text)
        verdict = extract_verdict(review_text)

        # 9. Save review
        review_dir = ensure_review_dir(repo_root, config["review_dir"])
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        mode_tag = "critical" if use_critical else ("skill" if use_skill else "inline")
        filename = f"{timestamp}_pr{pr_number}_{mode_tag}.md"
        output_path = Path(args.output) if getattr(args, "output", None) else review_dir / filename
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(review_text)

        # Print review
        print(render_markdown(review_text))
        print()
        print(f"Verdict: {verdict or 'UNKNOWN'}")
        print(format_cost(result))
        print(f"Review saved: {output_path}")

        return 0

    finally:
        # Cleanup temp file
        try:
            os.unlink(context_path)
        except OSError:
            pass


def cmd_improve(args: argparse.Namespace, config: dict) -> int:
    """Execute the improve command."""
    repo_root = get_repo_root()
    review_dir = ensure_review_dir(repo_root, config["review_dir"])

    review_text = get_latest_review(review_dir)
    if review_text is None:
        print("Error: no review found. Run 'lcr review' first.", file=sys.stderr)
        return 1

    review_path = get_latest_review_path(review_dir)
    print(f"Improving based on: {review_path.relative_to(repo_root)}")

    if args.interactive:
        # Launch interactive Claude Code session with review as context
        prompt = (
            "I have a code review to address. Here are the findings:\n\n"
            f"{review_text}\n\n"
            "Let's work through the BLOCKING and IMPORTANT issues together."
        )
        cmd = ["claude", "--model", config["model"]]
        print("Launching interactive Claude Code session with review loaded...")
        print()
        result = subprocess.run(cmd, cwd=repo_root, input=prompt, text=True)
        return result.returncode

    prompt = build_improve_prompt(review_text)

    print(f"Model: {config['model']}")
    print("Applying fixes...")
    print()

    result = run_claude(prompt, repo_root, config)
    if result is None:
        return 1

    improve_text = strip_preamble(result.text)
    print(render_markdown(improve_text))
    print()
    print(format_cost(result))
    print("Changes left unstaged. Review with 'git diff' and commit when ready.")

    return 0


def cmd_loop(args: argparse.Namespace, config: dict) -> int:
    """Execute the loop command (review → improve → review → ...)."""
    max_passes = args.max_passes or config["loop"]["max_passes"]
    stop_on = config["loop"]["stop_on"]

    repo_root = get_repo_root()
    branch = get_current_branch()
    base_branch = args.base or detect_base_branch(config["base_branch_candidates"])

    if branch == base_branch:
        print(f"Error: currently on base branch '{base_branch}'. Check out a feature branch first.", file=sys.stderr)
        return 1

    review_dir = ensure_review_dir(repo_root, config["review_dir"])
    safe_branch = sanitize_branch_name(branch)

    for pass_num in range(1, max_passes + 1):
        print(f"{'=' * 60}")
        print(f"  Pass {pass_num}/{max_passes}")
        print(f"{'=' * 60}")
        print()

        # Review (scoped to this branch's inline reviews)
        review_pattern = f"*_{safe_branch}_inline_pass*.md"
        previous_review = get_latest_review(review_dir, pattern=review_pattern) if pass_num > 1 else None
        prompt = build_review_prompt(branch, base_branch, pass_num, previous_review)

        print(f"[Review] Reviewing {branch} against {base_branch}...")
        review_result = run_claude(prompt, repo_root, config)
        if review_result is None:
            print("Review failed.", file=sys.stderr)
            return 1

        review_text = strip_preamble(review_result.text)
        verdict = extract_verdict(review_text)

        # Save review
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{timestamp}_{safe_branch}_inline_pass{pass_num}.md"
        review_path = review_dir / filename
        review_path.write_text(review_text)

        print(render_markdown(review_text))
        print()
        print(f"Verdict: {verdict or 'UNKNOWN'}")
        print(format_cost(review_result))
        print(f"Review saved: {review_path.relative_to(repo_root)}")
        print()

        # Check if we should stop
        if verdict and verdict.upper() == stop_on:
            print(f"Received {stop_on} — stopping loop.")
            return 0

        if pass_num == max_passes:
            print(f"Max passes ({max_passes}) reached.")
            return 0 if verdict == stop_on else 1

        # Improve
        print(f"[Improve] Applying fixes...")
        improve_prompt = build_improve_prompt(review_text)
        improve_result = run_claude(improve_prompt, repo_root, config)
        if improve_result is None:
            print("Improve step failed.", file=sys.stderr)
            return 1

        improve_text = strip_preamble(improve_result.text)
        print(render_markdown(improve_text))
        print()
        print(format_cost(improve_result))
        print()

    return 0


def main():
    parser = argparse.ArgumentParser(
        prog="lcr",
        description="Local Code Review — fresh-eyes review for your branches",
    )
    parser.add_argument(
        "--model", help="Claude model to use (default: from config)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # review
    review_parser = subparsers.add_parser("review", help="Fresh-eyes code review of current branch or PR")
    review_parser.add_argument("--base", help="Base branch to diff against (default: auto-detect main/master)")
    review_parser.add_argument("--pass-number", type=int, help="Override pass number")
    review_parser.add_argument("--pr", help="PR number or URL to review")
    review_parser.add_argument("--no-checkout", action="store_true", help="Skip branch checkout (if already on the right branch)")
    review_parser.add_argument("--focus", help="Focus area for the review")
    review_parser.add_argument("--output", help="Save review to a specific file path")
    review_parser.add_argument("--skill", action="store_true", help="Use /local-review skill instead of inline prompt")
    review_parser.add_argument("--critical-review-skill", action="store_true", help="Use /critical-code-review skill instead of inline prompt")

    # improve
    improve_parser = subparsers.add_parser("improve", help="Apply fixes from the latest review")
    improve_parser.add_argument(
        "--interactive", action="store_true",
        help="Launch interactive Claude Code session instead of one-shot fix",
    )

    # loop
    loop_parser = subparsers.add_parser("loop", help="Iterative review-improve cycle until APPROVE")
    loop_parser.add_argument("--base", help="Base branch to diff against")
    loop_parser.add_argument("--max-passes", type=int, help="Max review-improve iterations (default: 3)")

    args = parser.parse_args()
    config = load_config()

    # CLI --model overrides config
    if args.model:
        config["model"] = args.model

    if args.command == "review":
        sys.exit(cmd_review(args, config))
    elif args.command == "improve":
        sys.exit(cmd_improve(args, config))
    elif args.command == "loop":
        sys.exit(cmd_loop(args, config))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
