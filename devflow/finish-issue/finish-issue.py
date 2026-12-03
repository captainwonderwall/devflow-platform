#!/usr/bin/env python3
from __future__ import annotations

import argparse
import atexit
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, SCRIPT_DIR)   # Homebrew: shared/ is sibling of finish-issue.py
VENDOR_DIR = os.path.join(REPO_ROOT, "vendor")
import glob as _glob
for _whl in sorted(_glob.glob(os.path.join(VENDOR_DIR, "*.whl"))):
    sys.path.insert(0, _whl)    # Dev: shared/ is at repo root

from devflow_sdk.domain.issue import fetch, remove_issue_context, read_issue_context
from devflow_sdk.domain.ide import close_intellij_project
from devflow_sdk.core.prompts import select, checkbox, Choice
from devflow_sdk.core.config import load_config, load_tool_config
from devflow_sdk.worktree_state import list_tracked_worktrees
from devflow_sdk.core.shell_function_check import check_shell_function
from devflow_sdk.core.git.worktree import query_worktrees, is_dirty, _cwd_inside_worktree
from devflow_sdk.domain.workspace import check_manager, find_for_issue
from devflow_sdk.core.git.shell_state import (
    _persist_branch_for_shell,
    _persist_worktree_for_shell,
    _persist_force_for_shell,
    _persist_force_delete_for_shell,
    _persist_worktree_path_for_shell,
    _clear_force_marker_for_shell,
)
from devflow_sdk.core.git.merge_check import (
    get_main_branch,
    is_merged,
    _branch_from_origin_head,
    _git_common_dir,
)
from devflow_sdk.worktree_state import remove_worktree
from devflow_sdk.core.ui import status, success, error, info
from devflow_sdk.core.summary import summary


TOOL_NAME = "finish-issue"

DIRTY_ABORT = "Abort"
DIRTY_DROP = "Drop uncommitted changes and continue"

UNMERGED_ABORT = "Abort"
UNMERGED_FORCE = "Force delete (branch not merged)"

INTELLIJ_CONTINUE = "Continue anyway (IntelliJ stays open)"
INTELLIJ_SKIP = "Skip this issue"

CLOSE_DONE = "done"
CLOSE_NOT_DONE = "not_done"
CLOSE_SKIP = "skip"

MERGED = "merged"
NOT_MERGED = "not_merged"
UNKNOWN = "unknown"

# Upper bound (seconds) on the merge-status checks run before showing the
# worktree picker. Checks still running at the deadline are shown as unknown.
MERGE_CHECK_TIMEOUT = 30


# ── Config ───────────────────────────────────────────────────────────────────

@dataclass
class FinishIssueConfig:
    """`tools.finish-issue` section of ~/.devflow/config.json."""
    jira_done_status: str = "Done"
    jira_not_done_status: str = "Won't Do"

    def validate(self):
        for name in ("jira_done_status", "jira_not_done_status"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"tools.{TOOL_NAME}.{name} must be a non-empty string")


def load_finish_issue_config():
    """Load the finish-issue tool config, falling back to defaults on any error."""
    try:
        return load_tool_config(load_config(), TOOL_NAME, FinishIssueConfig)
    except Exception as e:
        error(f"Warning: could not read finish-issue config ({e}); "
              f"using default Jira statuses.")
        return FinishIssueConfig()


# ── Git helpers ──────────────────────────────────────────────────────────────

def _safe_common_dir(path):
    """Return the git common dir for path, or None if it can't be determined."""
    try:
        return _git_common_dir(path)
    except Exception:
        return None


def _branch_at(path):
    """Return the branch checked out in the worktree at path, or None."""
    result = subprocess.run(
        ["git", "-C", path, "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True, text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return result.stdout.strip()


def _main_branch_for(path, worktrees):
    """Return the main branch of the repository owning the worktree at path."""
    if worktrees is not None:
        return get_main_branch(worktrees, path)
    result = subprocess.run(
        ["git", "-C", path, "rev-parse", "--abbrev-ref", "origin/HEAD"],
        capture_output=True, text=True,
    )
    ref = result.stdout.strip() if result.returncode == 0 else ""
    return _branch_from_origin_head(ref)


def _repo_dir_for(path):
    """Return a directory that will still exist after the worktree at path is
    removed and from which `gh` can resolve the repository (the main worktree
    for a regular clone, the repository itself for a bare clone)."""
    common = _safe_common_dir(path)
    if not isinstance(common, str) or not common:
        return None
    if os.path.basename(common) == ".git":
        return os.path.dirname(common)
    return common


# ── Merge status for the worktree picker ─────────────────────────────────────

@dataclass
class WorktreeStatus:
    merged: str = UNKNOWN
    dirty: bool = False


def _check_worktree_status(entry, worktrees):
    result = WorktreeStatus()
    try:
        result.dirty = is_dirty(entry.path)
    except Exception:
        pass
    try:
        branch = _branch_at(entry.path)
        main_branch = _main_branch_for(entry.path, worktrees) if branch else None
    except Exception:
        return result
    if not branch or not main_branch:
        return result
    try:
        result.merged = MERGED if is_merged(entry.path, branch, main_branch) else NOT_MERGED
    except BaseException:
        # is_merged calls sys.exit() when git fails unexpectedly.
        result.merged = UNKNOWN
    return result


def compute_worktree_statuses(entries, worktrees, timeout=MERGE_CHECK_TIMEOUT):
    """Return {path: WorktreeStatus} for every tracked entry.

    Worktrees of different repositories are checked in parallel. Worktrees of
    the same repository are checked one after another, because each merge check
    fetches origin and concurrent fetches into one repository contend for its
    lock files. Any check not finished within `timeout` seconds is reported as
    UNKNOWN; its daemon thread is abandoned so it cannot delay exit.
    """
    groups = {}
    for entry in entries:
        key = _safe_common_dir(entry.path)
        if not isinstance(key, str) or not key:
            key = entry.path
        groups.setdefault(key, []).append(entry)

    results = {}
    lock = threading.Lock()

    def worker(group):
        for entry in group:
            entry_status = _check_worktree_status(entry, worktrees)
            with lock:
                results[entry.path] = entry_status

    threads = [threading.Thread(target=worker, args=(group,), daemon=True)
               for group in groups.values()]
    for t in threads:
        t.start()
    deadline = time.monotonic() + timeout
    for t in threads:
        t.join(max(0.0, deadline - time.monotonic()))

    with lock:
        return {e.path: results.get(e.path, WorktreeStatus()) for e in entries}


def format_status_tag(worktree_status):
    tag = {
        MERGED: "✔ merged, can be removed",
        NOT_MERGED: "✘ not merged",
        UNKNOWN: "? merge status unknown",
    }[worktree_status.merged]
    if worktree_status.dirty:
        tag += ", ⚠ uncommitted changes"
    return tag


def worktree_choice_label(entry, worktree_status):
    return (f"{entry.ticket_id} ({entry.source}) → {entry.path}  "
            f"[{format_status_tag(worktree_status)}]")


def prompt_worktree_selection(tracked, statuses):
    """Show the tracked worktrees with their merge status. Merged worktrees are
    preselected. Returns the list of chosen entries, or None on Ctrl+C."""
    choices = [
        Choice(
            title=worktree_choice_label(e, statuses[e.path]),
            value=e.path,
            checked=statuses[e.path].merged == MERGED,
        )
        for e in tracked
    ]
    chosen_paths = checkbox("Select worktrees to finish:", choices)
    if chosen_paths is None:
        return None
    by_path = {e.path: e for e in tracked}
    return [by_path[p] for p in chosen_paths]


# ── Ticket closing ───────────────────────────────────────────────────────────

@dataclass
class FinishedIssue:
    """An issue whose worktree was removed (or, in --prepare mode, staged for
    removal by the shell function)."""
    issue_id: str
    source: str
    issue_url: str | None = None
    repo_dir: str | None = None


def parse_github_repo(url):
    """Return the `[HOST/]OWNER/REPO` slug for `gh -R` from an issue URL, or None."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parsed.netloc or len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if parsed.netloc.lower() == "github.com":
        return f"{owner}/{repo}"
    return f"{parsed.netloc}/{owner}/{repo}"


def _tool_error(result):
    return (result.stderr or result.stdout or f"exit code {result.returncode}").strip()


def close_jira_ticket(issue_id, jira_status):
    """Transition a JIRA work item. Returns None on success, else an error message."""
    cmd = ["acli", "jira", "workitem", "transition",
           "--key", issue_id, "--status", jira_status, "--yes", "--json"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        return "acli is not installed"
    if result.returncode != 0:
        return _tool_error(result)
    # acli exits 0 even when the transition fails; its JSON output reports
    # per-item status.
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
        if "failure" in (result.stdout or "").lower():
            return _tool_error(result)
        return None
    items = payload.get("results", []) if isinstance(payload, dict) else []
    failures = [r for r in items
                if isinstance(r, dict) and str(r.get("status", "")).upper() != "SUCCESS"]
    if failures:
        return "; ".join(str(r.get("message") or r.get("status")) for r in failures)
    if isinstance(payload, dict) and payload.get("successCount") == 0:
        return "no work item was transitioned"
    return None


def close_github_issue(issue_id, reason, issue_url=None, repo_dir=None):
    """Close a GitHub issue. Returns None on success, else an error message."""
    cmd = ["gh", "issue", "close", str(issue_id), "--reason", reason]
    repo = parse_github_repo(issue_url)
    cwd = None
    if repo:
        cmd += ["-R", repo]
    else:
        cwd = repo_dir
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    except FileNotFoundError:
        return "gh is not installed"
    except OSError as e:
        return str(e)
    if result.returncode != 0:
        return _tool_error(result)
    return None


def _close_choices(finished, config):
    if finished.source == "jira":
        done = f"Done (→ {config.jira_done_status})"
        not_done = f"Not Done (→ {config.jira_not_done_status})"
    else:
        done = "Done (close as completed)"
        not_done = "Not Done (close as not planned)"
    return [
        Choice(title=done, value=CLOSE_DONE),
        Choice(title=not_done, value=CLOSE_NOT_DONE),
        Choice(title="Skip (leave open)", value=CLOSE_SKIP, checked=True),
    ]


def prompt_close_choice(finished, config):
    """Ask how to close one ticket. Skip is preselected, so pressing Enter never
    closes anything. Returns CLOSE_DONE / CLOSE_NOT_DONE / CLOSE_SKIP, or None
    on Ctrl+C."""
    return select(
        f"Close {finished.source.upper()} {finished.issue_id}?",
        _close_choices(finished, config),
        single=True,
    )


def close_tickets(finished_issues, config):
    """Offer to close the ticket of each finished issue. Failures are reported
    and recorded in the summary but never change the exit code."""
    for finished in finished_issues:
        choice = prompt_close_choice(finished, config)
        if choice is None:
            info("Skipping the remaining tickets.")
            return
        if choice == CLOSE_SKIP:
            continue

        label = f"{finished.source.upper()} {finished.issue_id}"
        if finished.source == "jira":
            outcome = (config.jira_done_status if choice == CLOSE_DONE
                       else config.jira_not_done_status)
            err = close_jira_ticket(finished.issue_id, outcome)
        else:
            outcome = "completed" if choice == CLOSE_DONE else "not planned"
            err = close_github_issue(finished.issue_id, outcome,
                                     finished.issue_url, finished.repo_dir)

        if err:
            error(f"Could not close {label}: {err}")
            summary.add("Close failed", f"{finished.issue_id} ({err.splitlines()[0]})")
        else:
            success(f"Closed {label} as '{outcome}'.")
            summary.add("Ticket closed", f"{finished.issue_id} ({outcome})")


def _stdin_is_interactive():
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def resolve_dirty_choice(choice):
    """Map the raw questionary.select() return value to 'abort' or 'drop'.
    Ctrl+C returns None from questionary, which we treat as 'abort'."""
    if choice == DIRTY_DROP:
        return "drop"
    return "abort"


def resolve_unmerged_choice(choice):
    """Map the raw questionary.select() return value to 'abort' or 'force'.
    Ctrl+C returns None from questionary, which we treat as 'abort'."""
    if choice == UNMERGED_FORCE:
        return "force"
    return "abort"


def prompt_dirty_tree_choice(branch):
    return select(
        f"Worktree for '{branch}' has uncommitted changes. What do you want to do?",
        [DIRTY_ABORT, DIRTY_DROP],
        single=True,
    )


def prompt_unmerged_choice(branch, main_branch):
    return select(
        f"Branch '{branch}' is not yet merged into '{main_branch}'. What do you want to do?",
        [UNMERGED_ABORT, UNMERGED_FORCE],
        single=True,
    )


def _close_intellij_for_issue(path, issue_id):
    """
    Attempt to close IntelliJ IDEA for the worktree at `path`.
    Returns True to continue processing the issue, False to skip it.
    """
    result = close_intellij_project(path)
    if result == "not_running":
        return True
    if result == "closed":
        status("Closed IntelliJ IDEA project.")
        return True
    choice = select(
        f"Could not close IntelliJ IDEA for '{issue_id}'. What would you like to do?",
        [INTELLIJ_CONTINUE, INTELLIJ_SKIP],
        single=True,
    )
    return choice == INTELLIJ_CONTINUE


def _finish_one(issue_id: str, issue_source: str, branch: str, path: str,
                main_branch: str, prepare: bool, known_merged: bool = False) -> bool:
    """
    Execute merge/dirty checks and worktree removal for a single issue.
    Returns True on success, False if the user aborted.

    known_merged=True skips the merge check (already confirmed by the picker).
    """
    force_delete = False
    if not known_merged and not is_merged(path, branch, main_branch):
        choice = resolve_unmerged_choice(prompt_unmerged_choice(branch, main_branch))
        if choice == "abort":
            error(f"Aborted: branch '{branch}' is not yet merged into '{main_branch}'. "
                  f"Merge it first, or re-run finish-issue and choose force delete.")
            return False
        force_delete = True
    else:
        status(f"Branch '{branch}' is merged into '{main_branch}'.")

    force_remove = False
    if is_dirty(path):
        choice = resolve_dirty_choice(prompt_dirty_tree_choice(branch))
        if choice == "abort":
            error(f"Aborted: worktree '{path}' has uncommitted changes. "
                  f"Commit, stash, or discard them, then re-run finish-issue.")
            return False
        force_remove = True

    if prepare:
        ok = _persist_branch_for_shell(main_branch)
        ok = _persist_worktree_for_shell(branch) and ok
        ok = _clear_force_marker_for_shell() and ok
        if force_remove:
            ok = _persist_force_for_shell() and ok
        if force_delete:
            ok = _persist_force_delete_for_shell() and ok
        ok = _persist_worktree_path_for_shell(path) and ok
        # The shell finalizes tracking only after wt confirms removal. A failed
        # switch or removal must leave this issue discoverable for a retry.
        return ok

    if _cwd_inside_worktree(path):
        error(f"You are currently inside the worktree for '{branch}' ({path}), "
              f"and finish-issue was invoked without shell integration (a plain Python "
              f"subprocess can never change your shell's directory). Removing it now "
              f"would leave your shell pointed at a deleted git worktree.\n\n"
              f"Fix: restart your shell (or run 'source ~/.zshrc' / 'source ~/.bashrc') "
              f"so it picks up the finish-issue shell function, then re-run "
              f"'finish-issue {issue_id}'. If the shell function isn't installed yet, "
              f"run the shell installer first (e.g. 'finish-issue/install.sh') and THEN "
              f"restart your shell — re-running the installer alone will not update a "
              f"terminal that is already open.\n"
              f"Alternatively, 'cd' out of this worktree first and re-run finish-issue.")
        return False

    repo_dir = _repo_dir_for(path)
    if not repo_dir:
        error(f"Could not determine the repository for worktree '{path}'. "
              "Nothing was removed; check that the worktree is still valid and retry.")
        return False
    status(f"Removing worktree...")
    if force_remove:
        # Pre-clean uncommitted changes so wt remove can proceed without --force,
        # keeping dirty removal separate from unmerged-branch deletion (-D).
        subprocess.run(
            ["git", "-C", path, "reset", "--hard", "HEAD"],
            capture_output=True, check=False,
        )
        subprocess.run(
            ["git", "-C", path, "clean", "-fd"],
            capture_output=True, check=False,
        )
    # Never inherit the caller's repository: the picker can span repositories
    # and can be opened from a non-git workspace directory. Block until removal
    # finishes before forgetting the worktree or cleaning leftover ignored files.
    cmd = ["wt", "-C", repo_dir, "remove", "--foreground"] + (["-D"] if force_delete else []) + [branch]
    try:
        result = subprocess.run(cmd, stdout=None, stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        error(f"Could not run '{' '.join(cmd)}': {exc}")
        return False
    if result.returncode != 0:
        error(f"'{' '.join(cmd)}' failed:\n{result.stderr}")
        return False

    remove_issue_context(path)
    remove_worktree(path)
    # wt remove deletes tracked files but may leave gitignored files (e.g. .idea/).
    # Remove the directory entirely if it still exists.
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)

    success(f"Removed worktree and branch '{branch}'.")
    summary.add("Branch deleted", branch)
    summary.add("Worktree removed", path)
    return True


def main():
    atexit.register(summary.print_summary)

    parser = argparse.ArgumentParser(
        description="Finish one or more JIRA or GitHub issues by removing their worktrees "
                     "once the associated branches have been merged."
    )
    parser.add_argument(
        "issue",
        nargs="*",
        default=None,
        help="JIRA issue key (e.g. VDP-46625) or GitHub issue number (e.g. 33). "
             "Accepts multiple keys to finish a batch. "
             "If omitted, the issue is read from the worktree's stored context.",
    )
    parser.add_argument(
        "--prepare",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--no-close",
        action="store_true",
        help="Do not offer to close the associated JIRA/GitHub tickets "
             "after the worktrees are removed.",
    )
    parser.add_argument("--finalize-removal", metavar="PATH", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.finalize_removal:
        path = args.finalize_removal
        if os.path.lexists(os.path.join(path, ".git")):
            error(f"Worktree '{path}' still has git metadata; keeping its tracking entry.")
            sys.exit(1)
        remove_issue_context(path)
        remove_worktree(path)
        return

    check_manager()
    check_shell_function(
        "# >>> finish-issue shell integration >>>",
        f"ERROR: finish-issue shell function is not installed or is out of date.\n"
        f"Re-run the installer: {os.path.join(SCRIPT_DIR, 'install.sh')}\n"
        "Then restart your shell or run: source {rc_path}",
        required_content=["command finish-issue --prepare", ".finish-issue-force", "finish-issue-worktree-path", 'rm -rf "$_worktree_path"', "finish-issue-force-delete", "wt -C", "--foreground -D", "--finalize-removal"],
    )

    tracked = list_tracked_worktrees()

    # Issue URLs known up front (from fetch); used to target `gh issue close`.
    issue_urls = {}
    # Realpaths of worktrees the picker already confirmed as merged.
    known_merged_paths = set()

    # ── Resolve which issues to process ──────────────────────────────────────
    if args.issue:
        issues_to_process = []
        for key in args.issue:
            issue = fetch(key)
            issues_to_process.append((issue['id'], issue['source']))
            if issue.get('url'):
                issue_urls[issue['id']] = issue['url']
            info(f"Issue: {issue['source'].upper()} {issue['id']}: {issue['title']}")
    else:
        cwd_entry = next(
            (e for e in tracked if _cwd_inside_worktree(e.path)),
            None,
        )
        if cwd_entry is not None:
            issues_to_process = [(cwd_entry.ticket_id, cwd_entry.source)]
            info(f"Issue: {cwd_entry.source.upper()} {cwd_entry.ticket_id}")
        else:
            if not tracked:
                info("No tracked worktrees found.")
                sys.exit(0)
            status("Checking which worktrees are merged...")
            statuses = compute_worktree_statuses(tracked, query_worktrees())
            chosen = prompt_worktree_selection(tracked, statuses)
            if chosen is None:
                sys.exit(1)
            issues_to_process = []
            for entry in chosen:
                issues_to_process.append((entry.ticket_id, entry.source))
                if statuses[entry.path].merged == MERGED:
                    known_merged_paths.add(os.path.realpath(entry.path))
                info(f"Issue: {entry.source.upper()} {entry.ticket_id}")

    multi = len(issues_to_process) > 1
    # --prepare (shell cwd-switch) only applies when finishing a single issue.
    use_prepare = args.prepare and not multi

    # ── Process each issue ───────────────────────────────────────────────────
    skipped = []
    finished = []
    offer_close = not args.no_close and _stdin_is_interactive()

    for issue_id, issue_source in issues_to_process:
        if multi:
            info(f"\n--- {issue_source.upper()} {issue_id} ---")

        worktrees = query_worktrees()

        if worktrees is not None:
            matches = find_for_issue(issue_id, issue_source)
            if not matches:
                error(f"No worktree found matching issue '{issue_id}'.")
                skipped.append(issue_id)
                continue
            if len(matches) > 1:
                error(f"Multiple worktrees match issue '{issue_id}':")
                for m in matches:
                    error(f"  {m.branch} -> {m.path}")
                error("Please remove the correct one manually, e.g.: wt remove <branch>")
                skipped.append(issue_id)
                continue
            match = matches[0]
            branch, path = match.branch, match.path
            if not path:
                error(f"Could not determine path for worktree '{branch}'.")
                skipped.append(issue_id)
                continue
        else:
            state_entry = next(
                (e for e in tracked if e.ticket_id.lower() == issue_id.lower()),
                None,
            )
            if state_entry is None:
                error(f"No tracked worktree found for '{issue_id}'.")
                skipped.append(issue_id)
                continue
            path = state_entry.path
            branch = _branch_at(path)
            if not branch:
                error(f"Could not determine branch for worktree at '{path}'.")
                skipped.append(issue_id)
                continue

        main_branch = _main_branch_for(path, worktrees)

        if not main_branch:
            error(f"Could not determine the main branch for '{issue_id}'.")
            skipped.append(issue_id)
            continue

        if not _close_intellij_for_issue(path, issue_id):
            skipped.append(issue_id)
            continue

        # Capture what ticket closing needs before the worktree (and its
        # stored issue context) is removed.
        issue_url = issue_urls.get(issue_id)
        repo_dir = None
        if offer_close and issue_source == "github":
            if not issue_url:
                context = read_issue_context(path) or {}
                issue_url = context.get("url") or None
            if not parse_github_repo(issue_url):
                repo_dir = _repo_dir_for(path)

        known_merged = os.path.realpath(path) in known_merged_paths
        if _finish_one(issue_id, issue_source, branch, path, main_branch, use_prepare,
                       known_merged=known_merged):
            finished.append(FinishedIssue(issue_id, issue_source, issue_url, repo_dir))
        else:
            skipped.append(issue_id)

    # ── Offer to close the tickets of the finished issues ───────────────────
    # In --prepare mode the shell function removes the worktree after this
    # process exits; a successfully staged removal counts as finished.
    if finished and offer_close:
        close_tickets(finished, load_finish_issue_config())
    elif finished and not args.no_close:
        info("Not an interactive terminal; skipping ticket closing.")

    if skipped:
        if multi:
            error(f"\nSkipped {len(skipped)} issue(s): {', '.join(skipped)}")
        else:
            sys.exit(1)


if __name__ == "__main__":
    main()
